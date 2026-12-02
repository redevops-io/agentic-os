#!/usr/bin/env python3
"""The Windows prebuild manifest and the checks that use it. Standard library only.

    windows_prebuild_manifest.py build  --arch x64|arm64 --repo DIR --commit C --tree T --run-id N --run-attempt N --workflow-sha SHA
                                        --installers DIR --payloads DIR --requests REQUESTS.sha256 --state DIR --out manifest.json
    windows_prebuild_manifest.py verify --manifest M [--commit C --tree T --repo DIR] [--payloads DIR --requests F] [--state DIR] [--installers DIR] [--record R]
    windows_prebuild_manifest.py digest FILE         (the PE Authenticode digest of a file, as this tool computes it)

The prebuild (windows-prebuild-r0prime*.yml) builds the unsigned installers and the signable payloads ONCE, with no credentials. This manifest names what it made: the source
commit and tree, the pins of the toolchain and dependencies, the workflow run, the sha256 of each installer, the sha256 AND the Authenticode digest of EVERY signable payload,
and a digest of the build tree the containers are repackaged around. Signing refuses unless the files it is about to sign are the ones named here and in the signed pre-sign
record; it never builds application code.

Authenticode digest. A signature changes a PE file in three places and appends one block: the checksum field, the certificate-table entry of the data directory, and the
certificate table at the end (padded to 8 bytes). The digest below is a sha256 over the file WITHOUT those, so that a signed payload and the unsigned payload it was made from
have the same digest, and any other change to the file changes it. The padding is normalized by dropping at most 7 trailing zero bytes before the certificate table, on both
sides. Data appended after the last section (the PyInstaller archive of the sidecar is such an overlay) is part of the digest."""
import argparse
import collections
import hashlib
import json
import os
import struct
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCHEMA = "redevops.windows-prebuild/1"
HEX64_LEN = 64
LOCKS = {"requirements_lock_sha256": "packaging/requirements.lock", "uv_lock_sha256": "uv.lock", "toolchain_env_sha256": "packaging/toolchain.env",
         "ui_lock_sha256": "packaging/projects_ui.lock.json", "tauri_conf_sha256": "deploy/launcher/src-tauri/tauri.conf.json"}


class Refuse(Exception):
    pass


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def pe_layout(data: bytes) -> Tuple[int, int, int, int]:
    """(checksum offset, certificate-entry offset, certificate table offset, certificate table size) of a PE file; raises Refuse when it is not one."""
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise Refuse("not a PE file (no MZ header)")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise Refuse("not a PE file (no PE signature)")
    opt = pe + 24
    magic = struct.unpack_from("<H", data, opt)[0]
    if magic not in (0x10B, 0x20B):
        raise Refuse("not a PE file (unknown optional header)")
    dirs = opt + (96 if magic == 0x10B else 112)
    cert_entry = dirs + 8 * 4
    cert_off, cert_size = struct.unpack_from("<II", data, cert_entry)
    return opt + 64, cert_entry, cert_off, cert_size


def authenticode_digest(path) -> str:
    data = Path(path).read_bytes()
    checksum, entry, cert_off, cert_size = pe_layout(data)
    end = cert_off if cert_off and cert_size else len(data)
    body = data[:end]
    stripped = 0
    while body.endswith(b"\0") and stripped < 7 and len(body) > entry + 8:
        body, stripped = body[:-1], stripped + 1                      # the padding a signer adds before the certificate table
    parts = [body[:checksum], body[checksum + 4:entry], body[entry + 8:]]
    return sha256_bytes(b"".join(parts))


def pe_machine(path) -> int:
    """The COFF machine of a PE file: 0x8664 x64, 0xAA64 ARM64."""
    data = Path(path).read_bytes()
    pe_layout(data)
    return struct.unpack_from("<H", data, struct.unpack_from("<I", data, 0x3C)[0] + 4)[0]


def has_signature(path) -> bool:
    _, _, cert_off, cert_size = pe_layout(Path(path).read_bytes())
    return bool(cert_off and cert_size)


def tree_digest(root: str) -> str:
    """sha256 over the sorted lines 'sha256  relative/path' of every file under root."""
    lines = []
    for dirpath, _, files in os.walk(root):
        for name in files:
            p = os.path.join(dirpath, name)
            lines.append(f"{sha256_file(p)}  {os.path.relpath(p, root).replace(os.sep, '/')}")
    return sha256_bytes(("\n".join(sorted(lines)) + "\n").encode("utf-8"))


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout.strip()


def role_of(name: str) -> str:
    low = name.lower()
    if "uninstall" in low or low.startswith("nst") or low.startswith("uninstaller"):
        return "nsis-uninstaller"
    if "sidecar" in low:
        return "sidecar"
    if "agentic-r0prime" in low or "launcher" in low:
        return "launcher"
    raise Refuse(f"cannot tell what the signable payload {name!r} is (not the launcher, the sidecar or the NSIS uninstaller)")


def read_requests(path: str) -> Dict[str, str]:
    """REQUESTS.sha256: '<sha256> <file name>' per line; returns {file name: sha256}."""
    out = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and len(parts[0]) == HEX64_LEN:
            out[os.path.basename(parts[1].strip())] = parts[0]
    if not out:
        raise Refuse(f"{path} names no payload")
    return out


def build(a: argparse.Namespace) -> dict:
    tree = git(a.repo, "rev-parse", f"{a.commit}^{{tree}}")
    if tree != a.tree:
        raise Refuse(f"the tree of {a.commit} is {tree}, not {a.tree}")
    pins = {}
    for key, rel in LOCKS.items():
        blob = subprocess.run(["git", "-C", a.repo, "show", f"{a.commit}:{rel}"], capture_output=True, check=True).stdout
        pins[key] = sha256_bytes(blob)
    requests = read_requests(a.requests)
    payloads = []
    for name, digest in sorted(requests.items()):
        path = os.path.join(a.payloads, name)
        if not os.path.isfile(path):
            raise Refuse(f"payload {name} is named in REQUESTS.sha256 and is not in the payloads folder")
        if sha256_file(path) != digest:
            raise Refuse(f"payload {name}: the file is not the one REQUESTS.sha256 names")
        if has_signature(path):
            raise Refuse(f"payload {name} is already signed: a prebuild makes unsigned files")
        payloads.append({"role": role_of(name), "name": name, "size": os.path.getsize(path), "sha256": digest, "authenticode_digest": authenticode_digest(path)})
    # the MSI build and the NSIS build each make their own launcher (found on a Windows runner): the same kind twice gets an ordinal, in the
    # order of the file names, so that every payload has its own role and the roles stay the same for the same set of files
    kinds = collections.Counter(p["role"] for p in payloads)
    seen_kind: Dict[str, int] = {}
    for p in payloads:
        if kinds[p["role"]] > 1:
            seen_kind[p["role"]] = seen_kind.get(p["role"], 0) + 1
            p["role"] = f"{p['role']}-{seen_kind[p['role']]}"
    if len({p["role"] for p in payloads}) != len(payloads):
        raise Refuse("two payloads have the same role")
    installers = {}
    for kind, suffix in (("msi", ".msi"), ("nsis", "-setup.exe")):
        found = [f for f in os.listdir(a.installers) if f.endswith(suffix)]
        if len(found) != 1:
            raise Refuse(f"expected one {kind} installer in {a.installers}, found {found}")
        p = os.path.join(a.installers, found[0])
        installers[kind] = {"name": found[0], "size": os.path.getsize(p), "sha256": sha256_file(p)}
    return {"schema": SCHEMA, "arch": a.arch, "source": {"commit": a.commit, "tree": a.tree}, "pins": pins,
            "workflow": {"run_id": str(a.run_id), "run_attempt": str(a.run_attempt), "sha": a.workflow_sha},
            "installers": installers, "payloads": payloads, "requests_sha256": sha256_file(a.requests), "state_tree_sha256": tree_digest(a.state)}


def verify(a: argparse.Namespace) -> List[str]:
    m = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    problems: List[str] = []

    def need(ok: bool, text: str) -> None:
        if not ok:
            problems.append(text)
    need(m.get("schema") == SCHEMA, f"schema is {m.get('schema')!r}")
    need(m.get("arch") in ("x64", "arm64"), "arch is not x64 or arm64")
    if a.arch:
        need(m.get("arch") == a.arch, f"the manifest is for {m.get('arch')}, this step is for {a.arch}")
    src = m.get("source") or {}
    if a.commit:
        need(src.get("commit") == a.commit, f"the manifest names commit {src.get('commit')!r}, not {a.commit}")
    if a.tree:
        need(src.get("tree") == a.tree, f"the manifest names tree {src.get('tree')!r}, not {a.tree}")
    if a.repo and a.commit:
        for key, rel in LOCKS.items():
            try:
                blob = subprocess.run(["git", "-C", a.repo, "show", f"{a.commit}:{rel}"], capture_output=True, check=True).stdout
                need((m.get("pins") or {}).get(key) == sha256_bytes(blob), f"{key} is not the hash of {rel} at the commit")
            except subprocess.CalledProcessError:
                problems.append(f"{rel} cannot be read at the commit")
    if a.run_id:
        need((m.get("workflow") or {}).get("run_id") == str(a.run_id), f"the manifest was made by run {(m.get('workflow') or {}).get('run_id')}, not {a.run_id}")
    names = [p.get("name") for p in m.get("payloads", [])]
    need(len(names) >= 2 and len(set(names)) == len(names) and len({p.get("role") for p in m.get("payloads", [])}) == len(names), "the payload list is empty, repeated or has a role twice")
    if a.payloads:
        folder = Path(a.payloads)
        present = {f.name for f in folder.iterdir() if f.is_file() and f.name != "REQUESTS.sha256"}
        extra = present - set(names)
        need(not extra, f"files in the payload folder that the manifest does not name: {sorted(extra)}")
        for p in m.get("payloads", []):
            f = folder / p["name"]
            if not f.is_file():
                problems.append(f"payload {p['name']} is missing")
            elif sha256_file(f) != p["sha256"]:
                problems.append(f"payload {p['name']}: sha256 {sha256_file(f)[:12]} is not the manifest's {p['sha256'][:12]}")
            else:
                try:
                    need(authenticode_digest(f) == p["authenticode_digest"] and not has_signature(f), f"payload {p['name']}: authenticode digest or signature state differs")
                except Refuse as e:
                    problems.append(f"payload {p['name']}: {e}")
    if a.requests:
        got = read_requests(a.requests)
        need(sha256_file(a.requests) == m.get("requests_sha256"), "REQUESTS.sha256 is not the manifest's")
        need(got == {p["name"]: p["sha256"] for p in m.get("payloads", [])}, "REQUESTS.sha256 names other payloads or hashes than the manifest")
    if a.state:
        need(tree_digest(a.state) == m.get("state_tree_sha256"), "the build tree is not the one the manifest names (state_tree_sha256)")
    if a.installers:
        for kind in ("msi", "nsis"):
            inst = (m.get("installers") or {}).get(kind) or {}
            f = Path(a.installers) / str(inst.get("name"))
            need(f.is_file() and sha256_file(f) == inst.get("sha256"), f"the {kind} installer is missing or is not the manifest's")
    if a.record:
        rec = json.loads(Path(a.record).read_text(encoding="utf-8"))
        want = {p["role"]: p["sha256"] for p in rec.get("windows_payloads" if m.get("arch") == "x64" else "windows_arm64_payloads", [])}
        need(want == {p["role"]: p["sha256"] for p in m.get("payloads", [])} and bool(want), "the signed pre-sign record names other payload hashes than the manifest")
        if m.get("arch") == "x64":
            arts = rec.get("artifacts", {})
            need(arts.get("windows-x64 (msi)") == (m.get("installers") or {}).get("msi", {}).get("sha256")
                 and arts.get("windows-x64 (nsis exe)") == (m.get("installers") or {}).get("nsis", {}).get("sha256"), "the record's Windows installers are not the manifest's")
        wp = rec.get("windows_prebuild" if m.get("arch") == "x64" else "windows_arm64_prebuild") or {}
        need(wp.get("manifest_sha256") == sha256_file(a.manifest) and wp.get("run_id") == (m.get("workflow") or {}).get("run_id"), "the record names another prebuild manifest or run")
    return problems


def signed_payloads(a: argparse.Namespace) -> List[str]:
    """Every file in --signed (the signed payloads) is a qualified payload with a signature, and every payload of the manifest is there once."""
    m = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    problems: List[str] = []
    by_digest = {p["authenticode_digest"]: p for p in m["payloads"]}
    seen = {}
    for dirpath, _, names in os.walk(a.signed):
        for n in names:
            f = os.path.join(dirpath, n)
            if not n.lower().endswith(".exe"):
                continue
            try:
                d = authenticode_digest(f)
            except Refuse as e:
                problems.append(f"{n}: {e}")
                continue
            p = by_digest.get(d)
            if p is None:
                problems.append(f"{n}: not one of the qualified payloads (authenticode digest {d[:12]})")
            elif not has_signature(f):
                problems.append(f"{n}: the payload is not signed")
            elif p["role"] in seen:
                problems.append(f"{n}: a second signed file for the role {p['role']}")
            elif sha256_file(f) == p["sha256"]:
                problems.append(f"{n}: identical to the unsigned payload")
            else:
                seen[p["role"]] = n
    for p in m["payloads"]:
        if p["role"] not in seen:
            problems.append(f"no signed file for the payload {p['name']} ({p['role']})")
    return problems


def state_compare(a: argparse.Namespace) -> List[str]:
    """The build tree after repackaging against the tree the prebuild made: every file is the same, except a signable payload that was replaced by its signed self.
    A new file, a missing file, or any other changed file (an executable rebuilt, a resource touched) is a problem."""
    m = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    by_sha = {p["sha256"]: p for p in m["payloads"]}
    problems: List[str] = []
    def listing(root):
        out = {}
        for dirpath, _, names in os.walk(root):
            for n in names:
                p = os.path.join(dirpath, n)
                out[os.path.relpath(p, root).replace(os.sep, "/")] = p
        return out
    before, after = listing(a.before), listing(a.after)
    for rel in sorted(set(before) - set(after)):
        problems.append(f"missing after repackaging: {rel}")
    for rel in sorted(set(after) - set(before)):
        problems.append(f"new after repackaging: {rel}")
    for rel in sorted(set(before) & set(after)):
        hb, ha = sha256_file(before[rel]), sha256_file(after[rel])
        if hb == ha:
            continue
        p = by_sha.get(hb)
        if p is None:
            problems.append(f"changed, and not a signable payload: {rel}")
        else:
            try:
                if not has_signature(after[rel]) or authenticode_digest(after[rel]) != p["authenticode_digest"]:
                    problems.append(f"{rel}: a payload changed beyond its signature")
            except Refuse as e:
                problems.append(f"{rel}: {e}")
    return problems


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    for n in ("arch", "repo", "commit", "tree", "run-id", "run-attempt", "workflow-sha", "installers", "payloads", "requests", "state", "out"):
        b.add_argument("--" + n, required=True)
    v = sub.add_parser("verify")
    for n in ("manifest", "commit", "tree", "repo", "payloads", "requests", "state", "installers", "record", "arch", "run-id"):
        v.add_argument("--" + n, default=None, required=(n == "manifest"))
    d = sub.add_parser("digest")
    d.add_argument("file")
    sg = sub.add_parser("signed")
    sg.add_argument("--manifest", required=True)
    sg.add_argument("--signed", required=True)
    sc = sub.add_parser("state-compare")
    sc.add_argument("--manifest", required=True)
    sc.add_argument("--before", required=True)
    sc.add_argument("--after", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "digest":
            print(authenticode_digest(a.file))
            return 0
        if a.cmd == "build":
            Path(a.out).write_text(json.dumps(build(a), indent=1, sort_keys=True) + "\n", encoding="utf-8")
            print(f"prebuild manifest written: {a.out} (sha256 {sha256_file(a.out)})")
            return 0
        problems = signed_payloads(a) if a.cmd == "signed" else state_compare(a) if a.cmd == "state-compare" else verify(a)
    except (Refuse, OSError, ValueError, subprocess.CalledProcessError) as e:
        print(f"PREBUILD MANIFEST REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if problems:
        print("PREBUILD MANIFEST REFUSED:", file=sys.stderr)
        for p in problems:
            print("  - " + p, file=sys.stderr)
        return 1
    print(f"{a.cmd}: ok (manifest sha256 {sha256_file(a.manifest)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
