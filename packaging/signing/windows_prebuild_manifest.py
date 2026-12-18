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
import tempfile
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


def _digest(data: bytes, layout: Tuple[int, int, int, int], end: int) -> str:
    checksum, entry, _, _ = layout
    return sha256_bytes(b"".join([data[:checksum], data[checksum + 4:entry], data[entry + 8:end]]))


def authenticode_digest(path, unsigned_size: Optional[int] = None) -> str:
    """The PE Authenticode digest: sha256 over the file without the checksum field, the certificate-table entry and the certificate table.

    A signer pads the file to a multiple of 8 bytes before it appends the certificate table, so a signed file is longer than the file that was signed. The padding is not guessed from
    trailing zeros (a PyInstaller archive can end in zeros of its own: seen on the arm64 sidecar, 40172557 bytes before and 40172560 after): a SIGNED file is only digested together with
    the size of its unsigned self, which must leave 0 to 7 zero bytes before the certificate table. An unsigned file is digested whole."""
    data = Path(path).read_bytes()
    layout = pe_layout(data)
    cert_off, cert_size = layout[2], layout[3]
    if not (cert_off and cert_size):
        return _digest(data, layout, len(data))
    if unsigned_size is None:
        raise Refuse(f"{os.path.basename(str(path))} is signed: its digest is only comparable with the size of the unsigned file it was made from")
    if cert_off + cert_size != len(data):
        raise Refuse(f"{os.path.basename(str(path))}: the certificate table (at {cert_off}, {cert_size} bytes) does not end at the end of the file ({len(data)} bytes): bytes after it are covered by no digest")
    pad = cert_off - unsigned_size
    if not 0 <= pad < 8 or any(data[unsigned_size:cert_off]):
        raise Refuse(f"{os.path.basename(str(path))}: the {pad} bytes between the unsigned size {unsigned_size} and the certificate table at {cert_off} are not 0 to 7 zero bytes of padding")
    return _digest(data, layout, unsigned_size)


def match_payload(path, payloads: List[dict]) -> Optional[dict]:
    """The payload of the manifest this file is: the unsigned file itself (same digest and size), or a signed file whose unsigned self it is (same digest at that payload's size)."""
    data = Path(path).read_bytes()
    layout = pe_layout(data)
    cert_off, cert_size = layout[2], layout[3]
    if not (cert_off and cert_size):
        d = _digest(data, layout, len(data))
        return next((p for p in payloads if p["authenticode_digest"] == d and int(p["size"]) == len(data)), None)
    if cert_off + cert_size != len(data):
        return None                                                 # bytes after the certificate table are covered by no digest: it is no payload of the manifest
    for p in payloads:
        pad = cert_off - int(p["size"])
        if 0 <= pad < 8 and not any(data[int(p["size"]):cert_off]) and _digest(data, layout, int(p["size"])) == p["authenticode_digest"]:
            return p
    return None


def pe_machine(path) -> int:
    """The COFF machine of a PE file: 0x8664 x64, 0xAA64 ARM64."""
    data = Path(path).read_bytes()
    pe_layout(data)
    return struct.unpack_from("<H", data, struct.unpack_from("<I", data, 0x3C)[0] + 4)[0]


def has_signature(path) -> bool:
    _, _, cert_off, cert_size = pe_layout(Path(path).read_bytes())
    return bool(cert_off and cert_size)


#: the rows post-sign-results.json carries: the release gate (windows-signed-qualification) and the arm64 Store-track assembler name exactly these
POST_SIGN_ROWS = ("every signed payload and both installers have a valid Authenticode signature, chain, EKU, signer and timestamp",
                  "every signed payload is a qualified payload signed, and each of them is covered once",
                  "the MSI holds the same files as the qualified one, byte for byte, except the signed payloads",
                  "the NSIS setup holds the same files as the qualified one, byte for byte, except the signed payloads",
                  "the MSI's tables, binary streams and summary are the qualified MSI's, except the product and package codes and the signed payloads' sizes",
                  "the Microsoft WebView2 offline installer in each installer is the one the prebuild recorded")


EXPECT_CN = "ReDevOps.io LLC"
EXPECT_EKUS = ("1.3.6.1.5.5.7.3.3", "1.3.6.1.4.1.311.97.1.0")      # code signing, and the Microsoft Artifact Signing (Trusted Signing) one the signing script also requires


def verify_signatures(verifier: str, files: List[str]) -> Dict[str, object]:
    """verify_signature_v2.py on every file, with the arguments the signing script itself uses for its own check: the exact signer CN, both EKUs and a REQUIRED timestamp
    (without --require-timestamp the verifier permits a file with no countersignature)."""
    args = ["--require-timestamp", "--expect-cn", EXPECT_CN]
    for eku in EXPECT_EKUS:
        args += ["--expect-eku", eku]
    r = subprocess.run([sys.executable, "-I", verifier, *args, *files], capture_output=True, text=True)
    passed = r.stdout.count("=> PASS")
    return {"files": [os.path.basename(f) for f in files], "passed": passed, "ok": r.returncode == 0 and passed == len(files), "exit": r.returncode, "output_tail": r.stdout[-1500:],
            "args": args}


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
    if low.startswith(("helper-", "rails-mcp")):        # the agent MCP helper (r0prime_win_signcommand.sh role 'helper'), a Tauri externalBin in every build
        return "helper"
    if "agentic-r0prime" in low or "launcher" in low:
        return "launcher"
    raise Refuse(f"cannot tell what the signable payload {name!r} is (not the launcher, the sidecar, the agent helper or the NSIS uninstaller)")


def missing_roles(roles) -> List[str]:
    """The payloads every Windows build must sign and the manifest lacks: the sidecar, the agent helper (rails-mcp, a Tauri externalBin
    in every build) and at least one launcher, on x64 as on arm64 (windows_arm64_store_track.py pe_ok). Without this an x64 manifest
    with no helper entry passed, and the installer shipped an unsigned rails-mcp.exe (review S-1)."""
    roles = set(roles)
    out = [r for r in ("sidecar", "helper") if r not in roles]
    if not any(r == "launcher" or r.startswith("launcher-") for r in roles):
        out.append("launcher")
    return out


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


WEBVIEW2_PATTERN = "*WebView2RuntimeInstaller*"


def webview2_hashes(seven_zip: str, msi: str, nsis: str) -> Dict[str, str]:
    """sha256 of the Microsoft WebView2 offline installer each installer embeds. tauri-bundler downloads it at bundle time from a moving Microsoft link and does not pin it
    (found in the trial: 'Downloading https://go.microsoft.com/fwlink/?linkid=2124701' in each bundle step), so it is recorded here and compared before signing."""
    out: Dict[str, str] = {}
    for kind, path in (("msi", msi), ("nsis", nsis)):
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run([seven_zip, "x", "-y", f"-o{tmp}", f"-ir!{WEBVIEW2_PATTERN}", path], capture_output=True, text=True)
            if r.returncode != 0:
                raise Refuse(f"7-Zip could not open the {kind} installer to find the WebView2 installer: {(r.stdout + r.stderr)[-300:]}")
            found = sorted(str(f) for f in Path(tmp).rglob("*") if f.is_file() and "webview2runtimeinstaller" in f.name.lower())
            if len(found) != 1:
                raise Refuse(f"expected one WebView2 offline installer in the {kind} installer, found {len(found)}")
            out[kind] = sha256_file(found[0])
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
    lacking = missing_roles(p["role"] for p in payloads)
    if lacking:
        raise Refuse(f"REQUESTS.sha256 names no {', no '.join(lacking)} payload: every Windows build signs the sidecar, the agent helper "
                     "(rails-mcp.exe) and the launcher")
    installers = {}
    for kind, suffix in (("msi", ".msi"), ("nsis", "-setup.exe")):
        found = [f for f in os.listdir(a.installers) if f.endswith(suffix)]
        if len(found) != 1:
            raise Refuse(f"expected one {kind} installer in {a.installers}, found {found}")
        p = os.path.join(a.installers, found[0])
        installers[kind] = {"name": found[0], "size": os.path.getsize(p), "sha256": sha256_file(p)}
    m = {"schema": SCHEMA, "arch": a.arch, "source": {"commit": a.commit, "tree": a.tree}, "pins": pins,
         "workflow": {"run_id": str(a.run_id), "run_attempt": str(a.run_attempt), "sha": a.workflow_sha},
         "installers": installers, "payloads": payloads, "requests_sha256": sha256_file(a.requests), "state_tree_sha256": tree_digest(a.state)}
    extra = {}
    for item in getattr(a, "extra_pin", None) or []:
        name, _, value = item.partition("=")
        if not name or not value or name in extra or name in LOCKS:
            raise Refuse(f"--extra-pin wants NAME=VALUE, once, not a lock name: {item!r}")
        extra[name] = value
    if extra:
        m["toolchain_pins"] = extra
    if getattr(a, "seven_zip", None):
        m["webview2"] = webview2_hashes(a.seven_zip, os.path.join(a.installers, installers["msi"]["name"]), os.path.join(a.installers, installers["nsis"]["name"]))
    return m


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
    lacking = missing_roles(p.get("role", "") for p in m.get("payloads", []))
    need(not lacking, f"the manifest names no {', no '.join(lacking)} payload (every Windows build signs the sidecar, the agent helper and the launcher)")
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
        if getattr(a, "seven_zip", None):
            try:
                need(webview2_hashes(a.seven_zip, str(Path(a.installers) / m["installers"]["msi"]["name"]), str(Path(a.installers) / m["installers"]["nsis"]["name"])) == m.get("webview2"),
                     "the WebView2 offline installers inside the installers are not the ones the manifest records")
            except (Refuse, KeyError) as e:
                problems.append(f"WebView2: {e}")
    w2 = m.get("webview2")
    if w2 is not None:
        need(isinstance(w2, dict) and set(w2) == {"msi", "nsis"} and all(isinstance(v, str) and len(v) == 64 for v in w2.values()), "webview2 is not {msi, nsis: sha256}")
    if m.get("arch") == "arm64":
        tp = m.get("toolchain_pins") or {}
        need(bool(tp.get("vcpkg_ref")) and bool(tp.get("vcpkg_openssl")) and "unrecorded" not in tp.values(), "an arm64 manifest records the vcpkg commit and the OpenSSL port version it built against")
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
    seen = {}
    for dirpath, _, names in os.walk(a.signed):
        for n in names:
            f = os.path.join(dirpath, n)
            if not n.lower().endswith(".exe"):
                continue
            try:
                p = match_payload(f, m["payloads"])
            except Refuse as e:
                problems.append(f"{n}: {e}")
                continue
            if p is None:
                problems.append(f"{n}: not one of the qualified payloads (no payload of the manifest has this digest at its size)")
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
                if not has_signature(after[rel]) or authenticode_digest(after[rel], int(p["size"])) != p["authenticode_digest"]:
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
    b.add_argument("--extra-pin", action="append", default=[], help="NAME=VALUE, a toolchain pin outside the locks (the arm64 build's vcpkg commit and OpenSSL port version)")
    b.add_argument("--seven-zip", help="7-Zip: records the sha256 of the WebView2 offline installer inside each installer")
    v = sub.add_parser("verify")
    for n in ("manifest", "commit", "tree", "repo", "payloads", "requests", "state", "installers", "record", "arch", "run-id"):
        v.add_argument("--" + n, default=None, required=(n == "manifest"))
    v.add_argument("--seven-zip", default=None, help="7-Zip: also recompute the WebView2 offline installer hashes from the installers")
    d = sub.add_parser("digest")
    d.add_argument("file")
    d.add_argument("--unsigned-size", type=int, help="needed for a signed file: the size of the unsigned file it was made from")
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
            print(authenticode_digest(a.file, getattr(a, "unsigned_size", None)))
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
