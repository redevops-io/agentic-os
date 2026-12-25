#!/usr/bin/env python3
"""Mirror the exact corresponding source of what an AppImage or a snap bundles: every Ubuntu source package its inventory names, at the exact source
version, as the archive published it, plus the sources of the AppImage runtime. Standard library only (git for the runtime's archive).

  ubuntu_sources.py fetch  --inventory INV.json [--inventory ...] --out DIR --index INDEX.json [--tools JSON]
  ubuntu_sources.py verify --index INDEX.json --dir DIR [--inventory INV.json ...] [--online]

fetch: for each (source package, source version) of the inventories, Launchpad's publishing record of that exact version in the Ubuntu primary archive
gives the archive's files (.dsc, .orig*, .debian.tar.* or .diff.gz) with their sha256 and size (`sourceFileUrls`, include_meta). Each file is downloaded
from the archive, its sha256 and size checked, and every file the .dsc lists checked against the .dsc's Checksums-Sha256. A version the archive does not
publish, a missing file or any mismatch refuses the whole run: there is no partial mirror. The AppImage runtime's sources are the ones
packaging/source-offer/linux-bundle-tools.json names for the type2-runtime commit in the runtime's bytes (a `git archive` of that commit, and the release
tarballs its build script pins by sha256).

The files are written under their release-asset names: the archive name with any character outside A-Z a-z 0-9 . _ + - replaced by "_" (the index
keeps the archive name; rename the files back before `dpkg-source -x`). INDEX.json (schema redevops.linux-bundle-sources/1) lists every file with its
asset name, archive name, sha256, size and origin URL, and which artifacts (by sha256) need which source package.

verify: every file of the index is in DIR with its sha256 and size, every source package an inventory needs is in the index, and (--online) every
Ubuntu file's sha256 is still the one Launchpad publishes for that source version: the files are the archive's own bytes, not ours.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import linux_bundle_inventory as inv_mod  # noqa: E402

SCHEMA = "redevops.linux-bundle-sources/1"
LP_API = "https://api.launchpad.net/1.0/ubuntu/+archive/primary"
ALLOWED_HOSTS = ("launchpad.net", "launchpadlibrarian.net", "github.com", "objects.githubusercontent.com", "codeload.github.com",
                 "release-assets.githubusercontent.com")
UA = {"User-Agent": "linux-bundle-sources/1"}


class Refused(Exception):
    pass


def asset_name(name: str) -> str:
    """The name a source file gets as a release asset: letters, digits, '.', '_' and '-' only. GitHub renames asset names with other
    characters, and Ubuntu file names carry '+' and '~' (gtk+3.0_3.24.41.orig.tar.xz, 1.2+dfsg-1~24.04.1); the index records both names."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def _get(url: str, tries: int = 4) -> bytes:
    host = urllib.parse.urlparse(url).hostname or ""
    if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise Refused(f"refusing to download from {host}")
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=300) as r:
                final = urllib.parse.urlparse(r.geturl())               # a redirect must stay on the archive's or GitHub's hosts, over https
                fh = final.hostname or ""
                if final.scheme != "https" or not any(fh == h or fh.endswith("." + h) for h in ALLOWED_HOSTS):
                    raise Refused(f"{url} redirected to {fh} ({final.scheme})")
                return r.read()
        except Refused:
            raise
        except Exception as e:                                          # noqa: BLE001  (network: retried, then refused)
            last = e
            time.sleep(2 * (i + 1))
    raise Refused(f"download failed: {url} ({type(last).__name__})")


def _json(url: str):
    return json.loads(_get(url).decode("utf-8"))


def launchpad_files(source: str, version: str, get_json=_json) -> list[dict]:
    """[{name, url, sha256, size}] of the exact source version, from the archive's publishing record."""
    q = urllib.parse.urlencode({"ws.op": "getPublishedSources", "source_name": source, "exact_match": "true", "version": version, "ws.size": "10"})
    pubs = get_json(f"{LP_API}?{q}").get("entries") or []
    pubs = [p for p in pubs if p.get("source_package_name") == source and p.get("source_package_version") == version]
    if not pubs:
        raise Refused(f"{source} {version}: the Ubuntu archive has no publication of this exact source version")
    files = get_json(pubs[0]["self_link"] + "?ws.op=sourceFileUrls&include_meta=true")
    out = []
    for f in files:
        name = urllib.parse.unquote(f["url"].rsplit("/", 1)[-1])
        if not re.fullmatch(r"[0-9a-f]{64}", str(f.get("sha256"))):
            raise Refused(f"{source} {version}: {name} has no sha256 in the publishing record")
        out.append({"name": name, "url": f["url"], "sha256": f["sha256"], "size": int(f["size"])})
    if not any(f["name"].endswith(".dsc") for f in out):
        raise Refused(f"{source} {version}: no .dsc among the archive's files")
    return sorted(out, key=lambda f: f["name"])


def dsc_checksums(text: str) -> dict:
    out, on = {}, False
    for line in text.splitlines():
        if line.startswith("Checksums-Sha256:"):
            on = True
            continue
        if on:
            if line.startswith(" "):
                parts = line.split()
                if len(parts) == 3:
                    out[parts[2]] = (parts[0], int(parts[1]))
            else:
                on = False
    return out


def _write(dest: Path, data: bytes, sha: str, size: int, what: str) -> None:
    if hashlib.sha256(data).hexdigest() != sha or len(data) != size:
        raise Refused(f"{what}: the downloaded bytes are not the ones published (sha256 or size)")
    if dest.exists():
        if inv_mod.sha256_file(dest) != sha:
            raise Refused(f"{dest.name}: two different files would have this asset name")
        return
    dest.write_bytes(data)


def fetch_ubuntu(source: str, version: str, out: Path, get=_get, get_json=_json) -> list[dict]:
    files = launchpad_files(source, version, get_json)
    recs, blobs = [], {}
    for f in files:
        data = get(f["url"])
        _write(out / asset_name(f["name"]), data, f["sha256"], f["size"], f"{source} {version} {f['name']}")
        blobs[f["name"]] = data
        recs.append({"name": f["name"], "asset": asset_name(f["name"]), "sha256": f["sha256"], "size": f["size"], "url": f["url"]})
    dsc = next(n for n in blobs if n.endswith(".dsc"))
    listed = dsc_checksums(blobs[dsc].decode("utf-8", "replace"))
    have = {r["name"]: (r["sha256"], r["size"]) for r in recs}
    for name, (sha, size) in listed.items():
        if have.get(name) != (sha, size):
            raise Refused(f"{source} {version}: {name} is listed in {dsc} but the archive's file differs or is missing")
    return recs


def fetch_runtime(entry: dict, out: Path, get=_get) -> list[dict]:
    recs = []
    for s in entry["sources"]:
        dest = out / asset_name(s["name"])
        if s["kind"] == "url":
            data = get(s["url"])
            if hashlib.sha256(data).hexdigest() != s["sha256"]:
                raise Refused(f"{s['name']}: not the bytes the runtime's build script pins (sha256)")
            if not dest.exists():
                dest.write_bytes(data)
            recs.append({"name": s["name"], "asset": dest.name, "sha256": s["sha256"], "size": len(data), "url": s["url"]})
        elif s["kind"] == "git-archive":
            with tempfile.TemporaryDirectory() as td:
                subprocess.run(["git", "init", "-q", td], check=True)
                subprocess.run(["git", "-C", td, "fetch", "-q", "--depth", "1", s["url"], s["commit"]], check=True)
                got = subprocess.run(["git", "-C", td, "rev-parse", "FETCH_HEAD"], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
                if got != s["commit"]:
                    raise Refused(f"{s['url']}: fetched {got}, wanted {s['commit']}")
                data = subprocess.run(["git", "-C", td, "archive", "--format=tar", f"--prefix={s['name'].removesuffix('.tar')}/", s["commit"]],
                                      check=True, capture_output=True).stdout
            dest.write_bytes(data)
            recs.append({"name": s["name"], "asset": dest.name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                         "url": f"{s['url']}/tree/{s['commit']}", "commit": s["commit"]})
        else:
            raise Refused(f"{s['name']}: unknown source kind {s['kind']}")
    return recs


def fetch(inventories: list[dict], out: Path, tools: dict, get=_get, get_json=_json) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    need: dict = {}
    runtimes: dict = {}
    for inv in inventories:
        unresolved = inv.get("unresolved") or []
        if unresolved:
            raise Refused(f"{inv['artifact']['name']}: {len(unresolved)} files are not attributed; there is no complete source list to mirror")
        for s in inv_mod.sources_of(inv):
            k = (s["source"], s["version"])
            need.setdefault(k, {"source": s["source"], "version": s["version"], "binaries": set(), "artifacts": set()})
            need[k]["binaries"] |= set(s["binaries"])
            need[k]["artifacts"].add(inv["artifact"]["sha256"])
        rt = inv.get("runtime")
        if rt:
            commits = (tools["kinds"]["appimage"].get("runtime") or {}).get("type2_runtime_commits") or {}
            full = [c for c in commits if rt.get("type2_runtime_commit") and c.startswith(rt["type2_runtime_commit"])]
            if len(full) != 1:
                raise Refused(f"{inv['artifact']['name']}: no single source entry for type2-runtime commit {rt.get('type2_runtime_commit')}")
            runtimes.setdefault(full[0], set()).add(inv["artifact"]["sha256"])
    packages = []
    for (src, ver), n in sorted(need.items()):
        files = fetch_ubuntu(src, ver, out, get, get_json)
        packages.append({"source": src, "version": ver, "origin": "ubuntu-archive", "binaries": sorted(n["binaries"]),
                         "artifacts": sorted(n["artifacts"]), "files": files})
    for commit, arts in sorted(runtimes.items()):
        entry = tools["kinds"]["appimage"]["runtime"]["type2_runtime_commits"][commit]
        packages.append({"source": "type2-runtime", "version": commit, "origin": "appimage-runtime", "binaries": [], "artifacts": sorted(arts),
                         "files": fetch_runtime(entry, out, get)})
    assets = [f["asset"] for p in packages for f in p["files"]]
    dup = sorted({a for a in assets if assets.count(a) > 1 and len({(f["sha256"]) for p in packages for f in p["files"] if f["asset"] == a}) > 1})
    if dup:
        raise Refused(f"asset names that would name two different files: {dup}")
    return {"schema": SCHEMA, "artifacts": sorted(({"name": i["artifact"]["name"], "sha256": i["artifact"]["sha256"], "kind": i["artifact"]["kind"],
                                                     "arch": i["artifact"]["arch"]} for i in inventories), key=lambda a: a["name"]),
            "packages": packages}


def verify(index: dict, directory: Path, inventories=(), online: bool = False, get_json=_json) -> list[str]:
    out = []
    if index.get("schema") != SCHEMA:
        return [f"not a {SCHEMA} document"]
    have = {}
    for p in index.get("packages") or []:
        for f in p.get("files") or []:
            have.setdefault(f["asset"], f)
            path = directory / f["asset"]
            if not path.is_file() or path.is_symlink():
                out.append(f"{f['asset']}: not in {directory.name}")
            elif path.stat().st_size != f["size"] or inv_mod.sha256_file(path) != f["sha256"]:
                out.append(f"{f['asset']}: sha256 or size differs from the index")
        if online and p.get("origin") == "ubuntu-archive":
            try:
                pub = {f["name"]: f["sha256"] for f in launchpad_files(p["source"], p["version"], get_json)}
            except Refused as e:
                out.append(str(e))
                continue
            for f in p["files"]:
                if pub.get(f["name"]) != f["sha256"]:
                    out.append(f"{p['source']} {p['version']}: {f['name']} is not the archive's file")
    by_src = {(p["source"], p["version"]): p for p in index.get("packages") or []}
    for inv in inventories:
        for s in inv_mod.sources_of(inv):
            p = by_src.get((s["source"], s["version"]))
            if p is None:
                out.append(f"{inv['artifact']['name']}: needs {s['source']} {s['version']}, which is not in the index")
            elif inv["artifact"]["sha256"] not in p.get("artifacts", []):
                out.append(f"{inv['artifact']['name']}: {s['source']} {s['version']} does not name this artifact")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--inventory", action="append", required=True, type=Path)
    f.add_argument("--out", required=True, type=Path)
    f.add_argument("--index", required=True, type=Path)
    f.add_argument("--tools", type=Path, default=inv_mod.TOOLS_FILE)
    v = sub.add_parser("verify")
    v.add_argument("--index", required=True, type=Path)
    v.add_argument("--dir", required=True, type=Path)
    v.add_argument("--inventory", action="append", default=[], type=Path)
    v.add_argument("--online", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "fetch":
            invs = [json.loads(p.read_text(encoding="utf-8")) for p in a.inventory]
            doc = fetch(invs, a.out, inv_mod.load_tools(a.tools))
            a.index.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
            n = sum(len(p["files"]) for p in doc["packages"])
            size = sum(f["size"] for p in doc["packages"] for f in p["files"])
            print(f"{a.index.name}: {len(doc['packages'])} source packages, {n} files, {size / 1e6:.1f} MB in {a.out}")
            return 0
        index = json.loads(a.index.read_text(encoding="utf-8"))
        probs = verify(index, a.dir, [json.loads(p.read_text(encoding="utf-8")) for p in a.inventory], a.online)
    except (Refused, inv_mod.Refused, OSError, ValueError, KeyError, subprocess.CalledProcessError) as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    for p in probs:
        print(f"PROBLEM: {p}")
    return 1 if probs else 0


if __name__ == "__main__":
    sys.exit(main())
