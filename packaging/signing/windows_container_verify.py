#!/usr/bin/env python3
"""The credential-free job that decides which repackaged containers may be signed. Standard library only; runs on a Windows runner (the Windows Installer COM object and 7-Zip are there).

    windows_container_verify.py --manifest M --unsigned-installers DIR --containers DIR --signed-payloads DIR --seven-zip 7z.exe --prebuild-run-id N --run-id N --run-attempt N
                                --workflow-sha SHA --arch x64|arm64 --out approved-containers.json --result container-verify.json

It is the check that used to run inside the credentialed job and could not read the MSI's tables there (they need Windows). It fails (exit 1, no approved list) unless:
  * windows_container_check.py passes: every payload inside the repackaged MSI and NSIS setup is byte for byte the file sign-inner signed, everything else is the qualified installers',
    and the WebView2 offline installer is the recorded one;
  * the repackaged MSI's TABLES (properties, custom actions, registry, services, launch conditions, sequences, files, components, directories), summary and binary streams are the
    qualified MSI's (windows_msi_tables.py): a custom action added to the repackaged MSI is refused HERE, before anything is signed.
On success it writes the approved list: the sha256 of each container, the manifest's hash, the prebuild run and the run and workflow sha that approved them. The signing job then only
re-hashes the files it is about to sign and refuses any that is not on the list (check_approved_containers.py); it extracts and parses no archive."""
import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import windows_container_check as wcc  # noqa: E402
import windows_msi_tables as wmt  # noqa: E402
import windows_prebuild_manifest as wpm  # noqa: E402

SCHEMA = "redevops.approved-containers/1"


def seven_zip_banner(seven_zip: str) -> str:
    """The first line 7-Zip prints about itself: the runner image's own 7-Zip opens the containers here, so the version it was is recorded with the decision."""
    try:
        r = subprocess.run([seven_zip], capture_output=True, text=True, timeout=30)
        return next((l.strip() for l in (r.stdout + r.stderr).splitlines() if "7-Zip" in l), "unknown")
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def run(a: argparse.Namespace, tables_fn=None, streams_fn=None, check_fn=None) -> dict:
    tables_fn = tables_fn or wmt.dump
    streams_fn = streams_fn or (lambda msi: wmt.streams(a.seven_zip, msi))
    check_fn = check_fn or wcc.run
    m = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    check = check_fn(argparse.Namespace(manifest=a.manifest, unsigned_installers=a.unsigned_installers, containers=a.containers, signed_payloads=a.signed_payloads,
                                        seven_zip=a.seven_zip, out=str(Path(a.result).with_name("container-check-detail.json"))))
    problems: List[str] = [f"content: {p}" for p in check["problems"]]
    found = {}
    for kind, suffix in (("msi", ".msi"), ("nsis", "-setup.exe")):
        files = [p for p in Path(a.containers).rglob("*") if p.is_file() and p.name.endswith(suffix)]
        if len(files) != 1:
            raise wpm.Refuse(f"expected one {kind} container in {a.containers}, found {len(files)}")
        found[kind] = files[0]
    unsigned_msi = next(p for p in Path(a.unsigned_installers).rglob("*.msi"))
    tables = wmt.compare(tables_fn(str(unsigned_msi)), tables_fn(str(found["msi"])), m, streams_fn(str(unsigned_msi)), streams_fn(str(found["msi"])))
    problems += [f"msi tables: {p}" for p in tables["problems"]]
    # which file holds which content: a File row's content is the qualified one's (a payload: its signed file), so contents cannot be permuted among files whose hashes are all known;
    # and every MsiFileHash row is the MD5 of the member it names
    contents = check.get("contents")
    if contents is None:
        problems.append("file contents: the content check returned no cabinet listing")
    else:
        tu = {t: v for t, v in (tables_fn(str(unsigned_msi)) or {}).get("tables", {}).items()}
        tr = {t: v for t, v in (tables_fn(str(found["msi"])) or {}).get("tables", {}).items()}
        mu, pu = wmt.file_members(tu, contents["unsigned_msi"]["by_name"], contents["unsigned_msi"]["md5s"])
        mr, pr = wmt.file_members(tr, contents["repackaged_msi"]["by_name"], contents["repackaged_msi"]["md5s"])
        problems += [f"file contents (qualified MSI): {p}" for p in pu] + [f"file contents (repackaged MSI): {p}" for p in pr]
        by_sha = {p["sha256"]: p for p in m["payloads"]}
        sbd = contents["signed_by_digest"]
        expected = {lab: (sbd.get(by_sha[h]["authenticode_digest"], h) if h in by_sha else h) for lab, h in mu.items()}
        for lab in sorted(set(expected) | set(mr)):
            if expected.get(lab) != mr.get(lab):
                problems.append(f"file contents: the file labelled {lab[:60]} holds {str(mr.get(lab))[:12]}, the qualified MSI's file holds {str(expected.get(lab))[:12]} (a payload: its signed file)")
    result = {"schema": "redevops.container-verify/1", "arch": a.arch, "seven_zip": seven_zip_banner(a.seven_zip), "problems": problems, "ok": not problems, "msi_tables_compared": tables["tables_compared"],
              "msi_streams_compared": tables["streams_compared"], "content_check_ok": check["ok"]}
    Path(a.result).write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    if problems:
        return result
    approved = {"schema": SCHEMA, "arch": a.arch, "manifest_sha256": wpm.sha256_file(a.manifest), "prebuild_run_id": str(a.prebuild_run_id),
                "workflow": {"run_id": str(a.run_id), "run_attempt": str(a.run_attempt), "sha": a.workflow_sha},
                "containers": {k: {"name": v.name, "size": v.stat().st_size, "sha256": wpm.sha256_file(v)} for k, v in found.items()},
                "checks": {"content": True, "msi_tables": True}}
    Path(a.out).write_text(json.dumps(approved, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    result["approved"] = approved
    return result


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for n in ("manifest", "unsigned-installers", "containers", "signed-payloads", "seven-zip", "prebuild-run-id", "run-id", "run-attempt", "workflow-sha", "arch", "out", "result"):
        ap.add_argument("--" + n, required=True)
    a = ap.parse_args(argv)
    try:
        r = run(a)
    except (wpm.Refuse, OSError, ValueError, subprocess.SubprocessError, StopIteration) as e:
        print(f"CONTAINER VERIFY REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    for p in r["problems"]:
        print("CONTAINER VERIFY: " + p, file=sys.stderr)
    print("container verify: " + ("both containers approved for signing" if r["ok"] else f"{len(r['problems'])} problems, nothing is approved"))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
