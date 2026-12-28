#!/usr/bin/env python3
"""Inventory of an ALREADY PUBLISHED AppImage or snap, whose build machine is gone: every bundled file is matched to the exact Ubuntu package
version it came from by downloading candidate .deb files from the Ubuntu archive (Launchpad's publishing records) and comparing bytes or ELF
build IDs. Standard library only (plus squashfs-tools, and zstd for the .deb files).

  ubuntu_archive.py scan --artifact FILE --kind appimage|snap --arch amd64|arm64 --first-party-deb APP.deb [--first-party-by-path]
                         --built-before ISO8601 --out INVENTORY.json [--cache DIR] [--root EXTRACTED_DIR]

Which packages to try: the package names this machine's dpkg database gives for the same file name or path (run it on an Ubuntu 24.04 machine
with the application's build dependencies installed: the names are those of the original build machine, the versions are not), and for a snap
every package whose /usr/share/doc directory the snap carries, starting with the source version its changelog.Debian.gz names. Which version:
the publications of that binary package in noble (Release, Updates and Security pockets) published before --built-before, newest first; the
first in which every ELF file it ships under a bundled file's name matches by bytes or build ID (and at least one file matches) is taken, and
only that version is used in the inventory. For a package whose bundled files are all non-ELF, that is the newest version with identical
bytes published before --built-before: the same bytes, possibly not the build the bundle saw. An AppImage ELF file found under no packaged
name (a -dev package's link name, filled with the runtime package's library) matches a chosen package's file with the same bytes or build
ID. Each .deb downloaded is checked against the sha256 of its publishing record.

--first-party-by-path: the snap's payload was unpacked from a .deb built inside the snap build, which was not published; the payload is then
recognised by the paths of the published .deb of the same version (the application's own install paths), not by its bytes.

The inventory has the schema of linux_bundle_inventory.py (resolver "ubuntu-archive", plus built_before). Exit 1 if a file stays unresolved.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import shutil
import sys
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import linux_bundle_inventory as L  # noqa: E402
import ubuntu_sources as U  # noqa: E402

LP = "https://api.launchpad.net/1.0"
#: the archive's Contents indexes (file path -> packages): only package NAMES are taken from them, never versions or bytes
CONTENTS = {"amd64": "http://archive.ubuntu.com/ubuntu/dists/{suite}/Contents-amd64.gz",
            "arm64": "http://ports.ubuntu.com/ubuntu-ports/dists/{suite}/Contents-arm64.gz"}
SUITES = ("noble", "noble-updates", "noble-security")
POCKETS = ("Release", "Updates", "Security")
MAX_VERSIONS = 8


def changelog_hints(root: Path) -> dict:
    """{binary package: source version} from usr/share/doc/<package>/changelog.Debian.gz (its first entry)."""
    out = {}
    doc = root / "usr" / "share" / "doc"
    if not doc.is_dir():
        return out
    for d in sorted(doc.iterdir()):
        f = d / "changelog.Debian.gz"
        if d.is_dir() and not d.is_symlink() and f.is_file():
            try:
                first = gzip.decompress(f.read_bytes()).split(b"\n", 1)[0].decode("utf-8", "replace")
            except (OSError, EOFError):
                continue
            m = re.match(r"(\S+) \((\S+)\)", first)
            if m:
                out[d.name] = m.group(2)
    return out


def _get_index(url: str) -> bytes:
    host = urllib.parse.urlparse(url).hostname or ""
    if host not in ("archive.ubuntu.com", "ports.ubuntu.com"):
        raise L.Refused(f"refusing to read a Contents index from {host}")
    with urllib.request.urlopen(urllib.request.Request(url, headers=U.UA), timeout=600) as r:
        return r.read()


def contents_names(arch: str, paths: set, bases: set, get_index=_get_index) -> dict:
    """{path in the archive: {package names}} for every Contents entry whose path is in `paths` or whose file name is in `bases`."""
    out: dict = {}
    for suite in SUITES:
        data = gzip.decompress(get_index(CONTENTS[arch].format(suite=suite)))
        for line in data.split(b"\n"):
            if not line or line.startswith(b"FILE "):
                continue
            path, _, locs = line.rpartition(b" ")
            path = path.strip().decode("utf-8", "replace")
            if path in paths or path.rsplit("/", 1)[-1] in bases:
                out.setdefault(path, set()).update(x.rsplit("/", 1)[-1] for x in locs.decode().split(","))
    return out


def binary_publications(package: str, arch: str, built_before: datetime, get_json=U._json) -> list[dict]:
    """[{version, source, source_version, date, self_link}] of `package` in noble for `arch` (or arch all), published before built_before, newest first."""
    q = urllib.parse.urlencode({"ws.op": "getPublishedBinaries", "binary_name": package, "exact_match": "true",
                                "distro_arch_series": f"{LP}/ubuntu/noble/{arch}", "ws.size": "75"})
    entries = (get_json(f"{LP}/ubuntu/+archive/primary?{q}") or {}).get("entries") or []
    out, seen = [], set()
    for e in entries:
        if e.get("binary_package_name") != package or e.get("pocket") not in POCKETS or not e.get("date_published"):
            continue
        when = datetime.fromisoformat(e["date_published"].replace("Z", "+00:00"))
        if when > built_before or e["binary_package_version"] in seen:
            continue
        seen.add(e["binary_package_version"])
        out.append({"version": e["binary_package_version"], "source": e.get("source_package_name"), "source_version": e.get("source_package_version"),
                    "date": e["date_published"], "self_link": e["self_link"]})
    return sorted(out, key=lambda x: x["date"], reverse=True)


def download_deb(pub: dict, cache: Path, get=U._get, get_json=U._json) -> Path:
    files = [f for f in get_json(pub["self_link"].replace("/1.0/", "/devel/", 1) + "?ws.op=binaryFileUrls&include_meta=true") if f["url"].endswith(".deb")]
    if len(files) != 1:
        raise L.Refused(f"{pub['self_link']}: expected one .deb, found {len(files)}")
    f = files[0]
    name = urllib.parse.unquote(f["url"].rsplit("/", 1)[-1])
    dest = cache / name
    if dest.is_file() and L.sha256_file(dest) == f["sha256"]:
        return dest
    data = get(f["url"])
    if hashlib.sha256(data).hexdigest() != f["sha256"]:
        raise L.Refused(f"{name}: not the bytes of its publishing record")
    dest.write_bytes(data)
    return dest


def first_party_by_path(deb: Path) -> tuple:
    d = L.read_deb(deb)
    return ({rel: {"type": "file", "sha256": None, "build_id": None} for rel, f in d["files"].items() if f["type"] == "file"}, {}, {})


class ArchiveIndex(L.Index):
    """The chosen .deb files of the archive. In an AppImage a library can also sit under the name of a link that ANOTHER package ships
    (a -dev package's libfoo.so -> the runtime package's libfoo.so.0.1.2, copied by linuxdeploy under the link's name): when no packaged
    file of that name matches, an ELF file with the same sha256 or build ID elsewhere in these packages is the match."""

    @classmethod
    def of(cls, idx: L.Index) -> "ArchiveIndex":
        out = cls(idx.name)
        out.by_path, out.by_base, out.packages, out.notices = idx.by_path, idx.by_base, idx.packages, idx.notices
        out.by_content = {}
        for cands in idx.by_path.values():
            for c in cands:
                if c.kind == "file":
                    out.by_content.setdefault(("sha256", c.sha256), []).append(c)
                    if c.build_id:
                        out.by_content.setdefault(("build-id", c.build_id), []).append(c)
        return out

    def match(self, e: dict, flattened: bool, allow_path_only: bool):
        c, how = super().match(e, flattened, allow_path_only)
        if c is not None or not flattened or not e.get("elf"):      # an ELF file only: identical small text files are in many packages
            return c, how
        for key in (("sha256", e.get("sha256")), ("build-id", e.get("build_id"))):
            hits = self.by_content.get(key) if key[1] else None
            if hits:
                self.last_ambiguous = sorted({f"{h.pkg['package']}={h.pkg['version']}" for h in hits})
                return hits[0], key[0] + " (under a link's name)"
        return c, how


def _ships(idx: L.Index, path: str, flattened: bool) -> bool:
    """Whether the package (idx: one .deb) has a regular file at that path, or of that file name in an AppImage, whose bundler flattens paths."""
    pool = idx.by_path.get(path, []) + (idx.by_base.get(path.rsplit("/", 1)[-1], []) if flattened else [])
    return any(c.kind == "file" for c in pool)


def resolve(entries: list[dict], kind: str, arch: str, fp: tuple, tools: dict, built_before: datetime, names: L.Index | None,
            hints: dict, cache: Path, get=U._get, get_json=U._json, log=print, get_index=_get_index) -> L.Index:
    """The Index of the exact package versions the artifact's files came from."""
    flattened = kind == "appimage"
    pending = L.classify(entries, kind, arch, fp, L.Index("ubuntu-archive"), tools)["unresolved"]
    by_path = {e["path"]: e for e in entries}
    chosen: dict = {}                                  # package -> deb path

    def candidates(path: str) -> list[str]:
        out = []
        if names is not None:
            pool = names.by_path.get(path, []) + (names.by_base.get(path.rsplit("/", 1)[-1], []) if flattened or not names.by_path.get(path) else [])
            out = sorted({c.pkg["package"] for c in pool})
        return out

    def try_package(pkg: str, files: list[str]) -> bool:
        pubs = binary_publications(pkg, arch, built_before, get_json)
        if pkg in hints:
            pubs.sort(key=lambda p: p["source_version"] != hints[pkg])
        for pub in pubs[:MAX_VERSIONS]:
            deb = download_deb(pub, cache, get, get_json)
            idx = L.debs_index([deb])
            matched = [f for f in files if idx.match(by_path[f], flattened, allow_path_only=False)[0] is not None]
            # a file is grouped under every package that has a file of that name (or path); the version is right when every ELF file this
            # package really ships under that name matches by bytes or build ID (another build of it would not). A file it does not ship
            # stays for the other candidates; a text file snapcraft rewrote may only match by path (checked afterwards).
            ships = [f for f in files if by_path[f].get("elf") and _ships(idx, f, flattened)]
            if files and matched and all(f in matched for f in ships):
                chosen[pkg] = deb
                log(f"  {pkg} {pub['version']}: {len(files)} files")
                return True
            if not files and idx.notices.get(pkg) is not None:
                chosen[pkg] = deb
                return True
        return False

    # a snap: the packages whose doc directories it carries, at the versions their changelogs name
    if kind == "snap":
        for pkg in sorted(hints):
            if pkg in chosen:
                continue
            idx_files = [f for f in pending]
            pubs = [p for p in binary_publications(pkg, arch, built_before, get_json) if p["source_version"] == hints[pkg]][:1]
            for pub in pubs:
                deb = download_deb(pub, cache, get, get_json)
                idx = L.debs_index([deb])
                hit = [f for f in idx_files if idx.match(by_path[f], False, allow_path_only=False)[0] is not None]
                if hit or idx.notices.get(pkg) is not None:
                    chosen[pkg] = deb
        idx = L.debs_index(sorted(chosen.values()))
        pending = [f for f in pending if idx.match(by_path[f], False, allow_path_only=False)[0] is None]
    # everything else: the package names this machine gives for the file name or path
    groups: dict = {}
    for f in pending:
        for pkg in candidates(f):
            if pkg not in chosen:
                groups.setdefault(pkg, []).append(f)
    for pkg, files in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        idx = ArchiveIndex.of(L.debs_index(sorted(chosen.values())) if chosen else L.Index("ubuntu-archive"))
        left = [f for f in files if idx.match(by_path[f], flattened, allow_path_only=False)[0] is None]
        if left:
            try_package(pkg, left)
    # what is left: the package names the archive's Contents indexes give for the path (a snap) or the file name (an AppImage)
    idx = ArchiveIndex.of(L.debs_index(sorted(chosen.values())) if chosen else L.Index("ubuntu-archive"))
    left = [f for f in pending if idx.match(by_path[f], flattened, allow_path_only=False)[0] is None]
    if left:
        found = contents_names(arch, set() if flattened else set(left), {f.rsplit("/", 1)[-1] for f in left} if flattened else set(), get_index)
        groups = {}
        for f in left:
            pkgs = set()
            for path, ps in found.items():
                if (flattened and path.rsplit("/", 1)[-1] == f.rsplit("/", 1)[-1]) or (not flattened and path == f):
                    pkgs |= ps
            for pkg in sorted(pkgs - set(chosen)):
                groups.setdefault(pkg, []).append(f)
        for pkg, files in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            idx = ArchiveIndex.of(L.debs_index(sorted(chosen.values())) if chosen else L.Index("ubuntu-archive"))
            still = [f for f in files if idx.match(by_path[f], flattened, allow_path_only=False)[0] is None]
            if still:
                try_package(pkg, still)
    final = ArchiveIndex.of(L.debs_index(sorted(chosen.values())) if chosen else L.Index("ubuntu-archive"))
    final.name = "ubuntu-archive"
    return final


def scan(artifact: Path, kind: str, arch: str, deb: Path, built_before: datetime, cache: Path, by_path_fp: bool = False,
         root: Path | None = None, names: L.Index | None = None, get=U._get, get_json=U._json, tools: dict | None = None) -> dict:
    tools = tools or L.load_tools()
    rt = L.runtime_facts(artifact) if kind == "appimage" else None
    tmp = None
    try:
        if root is None:
            tmp = Path(tempfile.mkdtemp(prefix="archive-inv-"))
            root = tmp / "root"
            L.unsquash(artifact, rt["offset"] if rt else 0, root)
        entries = L.walk(root)
        fp = first_party_by_path(deb) if by_path_fp else L.first_party_index(deb)
        hints = changelog_hints(root) if kind == "snap" else {}
        cache.mkdir(parents=True, exist_ok=True)
        idx = resolve(entries, kind, arch, fp, tools, built_before, names, hints, cache, get, get_json)
        # a snap file snapcraft rewrote matches by path only, and only within a package version already chosen: by its other files' bytes, or
        # (a snap package whose doc directory it carries) by the source version its changelog.Debian.gz names
        body = L.classify(entries, kind, arch, fp, idx, tools, root)
        if kind == "snap":
            idx.name = "staged-debs"                   # path-only matching within the proven versions
            body = L.classify(entries, kind, arch, fp, idx, tools, root)
            idx.name = "ubuntu-archive"
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    inv = {"schema": L.SCHEMA,
           "artifact": {"name": artifact.name, "sha256": L.sha256_file(artifact), "size": artifact.stat().st_size, "kind": kind, "arch": arch},
           "first_party_deb": {"name": deb.name, "sha256": L.sha256_file(deb), "matched_by": "path" if by_path_fp else "bytes or build ID"},
           "resolver": "ubuntu-archive", "built_before": built_before.isoformat(), "distribution": tools.get("distribution"), **body}
    if rt:
        inv["runtime"] = rt
    inv["sources"] = L.sources_of(inv)
    return inv


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--artifact", required=True, type=Path)
    s.add_argument("--kind", required=True, choices=L.KINDS)
    s.add_argument("--arch", required=True, choices=sorted(L.ARCHES))
    s.add_argument("--first-party-deb", required=True, type=Path)
    s.add_argument("--first-party-by-path", action="store_true")
    s.add_argument("--built-before", required=True)
    s.add_argument("--cache", type=Path, default=Path("deb-cache"))
    s.add_argument("--root", type=Path)
    s.add_argument("--dpkg-root", type=Path, default=Path("/"), help="the package database that gives package NAMES for file names")
    s.add_argument("--out", required=True, type=Path)
    a = ap.parse_args(argv)
    try:
        when = datetime.fromisoformat(a.built_before.replace("Z", "+00:00"))
        names = L.host_index(a.dpkg_root) if (a.dpkg_root / "var/lib/dpkg/status").is_file() else None
        inv = scan(a.artifact, a.kind, a.arch, a.first_party_deb, when, a.cache, a.first_party_by_path, a.root, names)
    except (L.Refused, U.Refused, OSError, ValueError, KeyError) as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(inv, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{a.out.name}: {len(inv['packages'])} packages from {len(inv['sources'])} source packages; unresolved {len(inv['unresolved'])}")
    for p in inv["unresolved"]:
        print(f"UNRESOLVED: {p}")
    return 1 if inv["unresolved"] else 0


if __name__ == "__main__":
    sys.exit(main())
