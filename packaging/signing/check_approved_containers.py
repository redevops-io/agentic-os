#!/usr/bin/env python3
"""The credentialed signing job's whole check of its input: the containers it is about to sign are exactly the ones the credential-free verify job approved. Standard library only.

    check_approved_containers.py --approved approved-containers.json --manifest prebuild-manifest.json --record presign-record.json --containers DIR --arch x64|arm64 --prebuild-run-id N
                                 --run-id N --workflow-sha SHA

It hashes files and reads two JSON documents. It opens no archive, runs no extractor and parses no installer (the point of moving the content checks out of the job that holds the Azure
token). It refuses: another schema or architecture; a manifest that is not the one the list was made against; another prebuild run; an approval made by another workflow run or sha;
a manifest that is not the one the owner-signed record names (whose signature the step before verifies), or a record that names another prebuild run; a container that is missing,
that is not on the list (by name and sha256), or that is one of two of a kind; any other installer file in the folder."""
import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import List, Optional

SCHEMA = "redevops.approved-containers/1"
KINDS = (("msi", ".msi"), ("nsis", "-setup.exe"))


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def problems(a: argparse.Namespace) -> List[str]:
    out: List[str] = []
    try:
        ap = json.loads(Path(a.approved).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"the approved list cannot be read: {e}"]
    if ap.get("schema") != SCHEMA:
        out.append(f"the list is of schema {ap.get('schema')!r}")
    if ap.get("arch") != a.arch:
        out.append(f"the list is for {ap.get('arch')!r}, this job is for {a.arch}")
    try:
        if ap.get("manifest_sha256") != sha256_file(a.manifest):
            out.append("the list was made against another prebuild manifest")
    except OSError as e:
        out.append(f"the manifest cannot be read: {e}")
    # the manifest the approval rests on is the one the owner's signed pre-sign record names (its signature is verified by the step before this one): the chain
    # owner-signed record -> manifest -> approved list -> the files about to be signed has no gap
    try:
        rec = json.loads(Path(a.record).read_text(encoding="utf-8"))
        key = "windows_prebuild" if a.arch == "x64" else "windows_arm64_prebuild"
        recorded = (rec.get(key) or {}).get("manifest_sha256")
        if not recorded or recorded != sha256_file(a.manifest):
            out.append(f"the prebuild manifest ({sha256_file(a.manifest)[:12]}) is not the one the owner-signed record names ({str(recorded)[:12]})")
        if recorded and ap.get("manifest_sha256") != recorded:
            out.append("the approved list was made against a manifest that is not the one the owner-signed record names")
        if str((rec.get(key) or {}).get("run_id")) != str(a.prebuild_run_id):
            out.append(f"the owner-signed record names prebuild run {(rec.get(key) or {}).get('run_id')}, not {a.prebuild_run_id}")
    except (OSError, ValueError) as e:
        out.append(f"the owner-signed record cannot be read: {e}")
    if str(ap.get("prebuild_run_id")) != str(a.prebuild_run_id):
        out.append(f"the list names prebuild run {ap.get('prebuild_run_id')}, not {a.prebuild_run_id}")
    wf = ap.get("workflow") or {}
    if str(wf.get("run_id")) != str(a.run_id) or wf.get("sha") != a.workflow_sha:
        out.append(f"the list was approved by run {wf.get('run_id')} at {str(wf.get('sha'))[:12]}, this is run {a.run_id} at {a.workflow_sha[:12]}")
    listed = ap.get("containers") or {}
    seen = []
    for kind, suffix in KINDS:
        files = [p for p in Path(a.containers).rglob("*") if p.is_file() and p.name.endswith(suffix)]
        if len(files) != 1:
            out.append(f"expected one {kind} container, found {len(files)}")
            continue
        seen.append(files[0])
        want = listed.get(kind) or {}
        if files[0].name != want.get("name") or sha256_file(files[0]) != want.get("sha256"):
            out.append(f"the {kind} container {files[0].name} ({sha256_file(files[0])[:12]}) is not the approved one ({str(want.get('name'))}, {str(want.get('sha256'))[:12]})")
    if set(listed) != {k for k, _ in KINDS}:
        out.append(f"the list names {sorted(listed)}, not exactly a msi and a nsis container")
    others = [p.name for p in Path(a.containers).rglob("*") if p.is_file() and p.suffix.lower() in (".msi", ".exe") and p not in seen]
    out += [f"{n}: an installer in the folder that is not on the list" for n in others if n.endswith(("-setup.exe", ".msi"))]
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for n in ("approved", "manifest", "record", "containers", "arch", "prebuild-run-id", "run-id", "workflow-sha"):
        ap.add_argument("--" + n, required=True)
    a = ap.parse_args(argv)
    bad = problems(a)
    for p in bad:
        print("APPROVED CONTAINERS: " + p, file=sys.stderr)
    print("the containers to be signed are exactly the approved ones" if not bad else "")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
