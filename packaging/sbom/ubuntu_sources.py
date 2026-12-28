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
file is upstream's own bytes: an Ubuntu file has the sha256 Launchpad publishes for that source version; an AppImage runtime file has the sha256
linux-bundle-tools.json pins, or is a `git archive` of the pinned commit made again; a hosted copy of a third-party source (origin "registry", added by
scripts/release/third_party_copies.py, owner ruling 2026-12-26) has the checksum crates.io's index, PyPI or the npm registry records for that exact
version, or the sha256 installer-components.json pins for its address. Those files are not ours, so the release privacy scan does not read them
(release_manifest.py verbatim-sources); this check is what lets it skip them.
"""
from __future__ import annotations

import argparse
import base64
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
                 "release-assets.githubusercontent.com",
                 # the registries' own records of a hosted copy's file (origin "registry", scripts/release/third_party_copies.py)
                 "index.crates.io", "pypi.org", "registry.npmjs.org")
INSTALLER_COMPONENTS = Path(__file__).resolve().parent.parent / "source-offer" / "installer-components.json"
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


def git_archive(url: str, commit: str, name: str) -> bytes:
    """`git archive` (tar, no compression) of exactly `commit`: the same commit gives the same bytes, so it can be made again to check a mirror."""
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init", "-q", td], check=True)
        subprocess.run(["git", "-C", td, "fetch", "-q", "--depth", "1", url, commit], check=True)
        got = subprocess.run(["git", "-C", td, "rev-parse", "FETCH_HEAD"], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
        if got != commit:
            raise Refused(f"{url}: fetched {got}, wanted {commit}")
        return subprocess.run(["git", "-C", td, "archive", "--format=tar", f"--prefix={name.removesuffix('.tar')}/", commit],
                              check=True, capture_output=True).stdout


def runtime_pins(tools: dict) -> dict:
    """{file name: source entry} of every AppImage runtime source linux-bundle-tools.json names."""
    commits = ((tools.get("kinds") or {}).get("appimage", {}).get("runtime") or {}).get("type2_runtime_commits") or {}
    return {s["name"]: s for entry in commits.values() for s in entry["sources"]}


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
            data = git_archive(s["url"], s["commit"], s["name"])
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


def _crate_index_path(name: str) -> str:
    n = name.lower()
    return f"{len(n)}/{n}" if len(n) <= 2 else f"3/{n[0]}/{n}" if len(n) == 3 else f"{n[:2]}/{n[2:4]}/{n}"


def npm_integrity(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def registry_problems(p: dict, get_json=_json, get=None, pins_file: Path = INSTALLER_COMPONENTS) -> list[str]:
    """A hosted exact-source copy (origin "registry": owner ruling 2026-12-26, scripts/release/third_party_copies.py) is the registry's own file of
    that exact version: a crate has the checksum crates.io's index records for it, a PyPI sdist the sha256 PyPI publishes, an npm tarball the
    integrity the registry publishes (verify checks the bytes against it), any other file the sha256 installer-components.json pins for its address."""
    get = get or _get
    label = f"{p.get('source')} {p.get('version')}"
    reg, out = p.get("registry"), []
    for f in p.get("files") or []:
        try:
            if reg == "crates.io":
                if f["name"] != f"{p['source']}-{p['version']}.crate":
                    out.append(f"{label}: {f['name']} is not the crate file of this exact version")
                    continue
                lines = [json.loads(x) for x in get(f"https://index.crates.io/{_crate_index_path(p['source'])}").decode("utf-8").splitlines() if x.strip()]
                rec = next((x for x in lines if x.get("name") == p["source"] and x.get("vers") == p["version"]), None)
                if rec is None or rec.get("cksum") != f["sha256"]:
                    out.append(f"{label}: {f['name']} is not the file crates.io's index records for this version (cksum)")
            elif reg == "pypi":
                doc = get_json(f"https://pypi.org/pypi/{urllib.parse.quote(p['source'])}/{urllib.parse.quote(p['version'])}/json")
                if not any(u.get("filename") == f["name"] and (u.get("digests") or {}).get("sha256") == f["sha256"] for u in doc.get("urls") or []):
                    out.append(f"{label}: {f['name']} is not a file PyPI publishes for this version with this sha256")
            elif reg == "npm":
                dist = (get_json(f"https://registry.npmjs.org/{p['source']}/{urllib.parse.quote(p['version'])}") or {}).get("dist") or {}
                if not f.get("integrity") or dist.get("integrity") != f["integrity"] or dist.get("tarball") != f.get("url"):
                    out.append(f"{label}: {f['name']} is not the tarball (integrity) the npm registry publishes for this version")
            elif reg == "url":
                pins = json.loads(Path(pins_file).read_text(encoding="utf-8")).get("platforms") or {}
                if not any(x.get("source") == f.get("url") and x.get("sha256") == f["sha256"] for v in pins.values() for x in v.get("components") or []):
                    out.append(f"{label}: {f['name']} is not a file installer-components.json pins by address and sha256")
            else:
                out.append(f"{label}: unknown registry {reg!r}, so its bytes cannot be checked (fails closed)")
        except (Refused, OSError, ValueError, KeyError, AttributeError) as e:
            out.append(f"{label}: the registry's record of {f.get('name')} could not be read ({type(e).__name__}: {e})")
    return out


def anchor_problems(p: dict, tools: dict, get_json=_json, archive=git_archive, get=None) -> list[str]:
    """Are the index's files of this source package upstream's own bytes? Ubuntu files: the sha256 Launchpad publishes for that exact source version.
    AppImage runtime files: the sha256 linux-bundle-tools.json pins (release tarballs), or a `git archive` of the pinned commit made again here.
    Hosted copies of third-party sources (origin registry): registry_problems."""
    out = []
    if not p.get("files"):
        return [f"{p.get('source')} {p.get('version')}: no files to check"]
    if p.get("origin") == "registry":
        return registry_problems(p, get_json, get)
    if p.get("origin") == "ubuntu-archive":
        try:
            pub = {f["name"]: f["sha256"] for f in launchpad_files(p["source"], p["version"], get_json)}
        except Refused as e:
            return [str(e)]
        for f in p.get("files") or []:
            if pub.get(f["name"]) != f["sha256"]:
                out.append(f"{p['source']} {p['version']}: {f['name']} is not the archive's file")
    elif p.get("origin") == "appimage-runtime":
        pins = runtime_pins(tools)
        for f in p.get("files") or []:
            pin = pins.get(f["name"])
            if pin is None:
                out.append(f"{f['name']}: not a runtime source linux-bundle-tools.json names")
            elif pin["kind"] == "url":
                if pin["sha256"] != f["sha256"]:
                    out.append(f"{f['name']}: not the pinned release tarball (sha256)")
            elif pin["kind"] == "git-archive":
                try:
                    again = archive(pin["url"], pin["commit"], pin["name"])
                except (Refused, OSError, subprocess.CalledProcessError) as e:
                    out.append(f"{f['name']}: the pinned commit could not be archived again ({type(e).__name__})")
                    continue
                if hashlib.sha256(again).hexdigest() != f["sha256"]:
                    out.append(f"{f['name']}: not a git archive of the pinned commit {pin['commit'][:12]}")
            else:
                out.append(f"{f['name']}: pinned with an unknown source kind {pin.get('kind')!r}, so its bytes cannot be checked (fails closed)")
    else:
        out.append(f"{p.get('source')} {p.get('version')}: unknown origin {p.get('origin')!r}")
    return out


def verified_sha256s(index: dict, tools: dict | None = None, get_json=_json, archive=git_archive, directory: Path | None = None) -> tuple[set, list[str]]:
    """The sha256 values of the index's files whose bytes are upstream's own (anchor_problems), and the problems. A file is verbatim upstream bytes
    only if its whole source package is: one failing file withholds the package. A file anchored by its integrity (an npm tarball: the registry
    publishes no sha256) counts only when its bytes, in directory, have both the index's sha256 and that integrity."""
    if index.get("schema") != SCHEMA:
        return set(), [f"not a {SCHEMA} document"]
    tools = tools or inv_mod.load_tools()
    ok, probs = set(), []
    for p in index.get("packages") or []:
        bad = anchor_problems(p, tools, get_json, archive)
        for f in p.get("files") or []:
            if f.get("integrity"):
                path = directory / f["asset"] if directory is not None else None
                data = path.read_bytes() if path is not None and path.is_file() and not path.is_symlink() else None
                if data is None or hashlib.sha256(data).hexdigest() != f["sha256"] or npm_integrity(data) != f["integrity"]:
                    bad.append(f"{f['asset']}: its bytes are not shown to have the integrity the registry publishes")
        probs += bad
        if not bad:
            ok |= {f["sha256"] for f in p.get("files") or []}
    return ok, probs


#: the index of a release's application and component sources (scripts/release/backfill_linux_sources.py extra_sources)
APP_SCHEMA = "redevops.application-sources/1"
#: the registry a component source file of that index comes from, by the host it was downloaded from (backfill_linux_sources.COMPONENT_HOSTS)
REGISTRY_OF_HOST = {"static.crates.io": "crates.io", "files.pythonhosted.org": "pypi"}


def application_registry_index(index: dict) -> dict:
    """The registry files of an application-sources index as a document of this SCHEMA, origin "registry" packages, so that verified_sha256s checks
    them exactly as it checks hosted copies (registry_problems: crates.io's index cksum, PyPI's sha256 for that exact version). Its git-archive
    entries are not listed: they are archives of our own commits, never upstream bytes. A file from any other host gets no registry and fails closed.
    The registry's file name is the last part of the download address; a PyPI project is the part of that sdist name before -VERSION (PEP 625),
    and PyPI must still list that file name with that sha256 for that version, so a wrong guess can only fail."""
    packages = []
    for f in index.get("files") or []:
        if f.get("kind") != "registry-file":
            continue
        url, version = str(f.get("url") or ""), str(f.get("version") or "")
        registry = REGISTRY_OF_HOST.get(urllib.parse.urlparse(url).hostname or "") if url.startswith("https://") else None
        name = url.rsplit("/", 1)[-1]
        source = str(f.get("name") or "")
        if registry == "pypi":
            source = next((name[: -len(f"-{version}{ext}")] for ext in (".tar.gz", ".zip") if version and name.endswith(f"-{version}{ext}")), source)
        packages.append({"source": source, "version": version, "origin": "registry", "registry": registry,
                         "files": [{"name": name, "asset": f.get("asset"), "sha256": f.get("sha256"), "size": f.get("size")}]})
    return {"schema": SCHEMA, "packages": packages}


def verified_assets(index: dict, tools: dict | None = None, get_json=_json, archive=git_archive, directory: Path | None = None) -> tuple[dict, list[str]]:
    """({asset name: sha256}, problems): the files of a source index (this SCHEMA, or an application-sources index's registry files) whose bytes
    verified_sha256s proves are upstream's own, by the asset name the index gives them. An asset name the index gives two different sha256 values is
    not among them."""
    if index.get("schema") == APP_SCHEMA:
        index = application_registry_index(index)
    good, probs = verified_sha256s(index, tools, get_json, archive, directory)
    out, clash = {}, set()
    for p in index.get("packages") or []:
        for f in p.get("files") or []:
            name, digest = f.get("asset"), f.get("sha256")
            if not name:
                continue
            if out.get(name, digest) != digest:
                clash.add(name)
            out[name] = digest
    for name in sorted(clash):
        probs.append(f"{name}: the index gives this asset name two different sha256 values")
    return {n: d for n, d in out.items() if n not in clash and d in good}, probs


def verify(index: dict, directory: Path, inventories=(), online: bool = False, get_json=_json, tools: dict | None = None, archive=git_archive) -> list[str]:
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
            elif f.get("integrity") and npm_integrity(path.read_bytes()) != f["integrity"]:
                out.append(f"{f['asset']}: its bytes do not have the integrity the index records")
        if online:
            out += anchor_problems(p, tools or inv_mod.load_tools(), get_json, archive)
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
