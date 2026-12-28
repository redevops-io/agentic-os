#!/usr/bin/env python3
"""Publish, on an EXISTING release, the exact Ubuntu sources of the Linux bundles that release already distributes (owner ruling 2026-12-25 for
release r0prime-v0.1.12, desktop 0.1.11). Driven by .github/workflows/backfill-linux-sources.yml; standard library only.

  backfill_linux_sources.py fetch      --plan P --arch amd64|arm64 --out DIR      download the published files of that architecture, digests checked
  backfill_linux_sources.py inventory  --plan P --arch A --dir DIR --out DIR       ubuntu_archive.py scan of each bundle (nothing is rebuilt)
  backfill_linux_sources.py extra-sources --plan P --out DIR                      the plan's application and component sources, digests checked
  backfill_linux_sources.py stage      --plan P --inventories DIR --sources DIR [--extras DIR] --into NEWDIR   the files to put on the release
  backfill_linux_sources.py upload-plan --plan P --release-json F --assets F --staged DIR    names to upload (an identical asset already there is skipped)
  backfill_linux_sources.py published-check --plan P --before F --after F --staged DIR   (the release's assets as JSON lines)

The plan (packaging/release/backfill/<release tag>-linux-sources.json) names each bundle, where it was published and its digest: the AppImages and
.debs by the sha256 the release's signed manifest records, the snaps by the Snap Store's sha3-384. What goes on the release: each bundle's
inventory (the exact package, version, source package and source version of every bundled file, matched by bytes or ELF build ID against the
archive's own .deb files), one index of the source files, and the source files themselves, the Ubuntu archive's bytes. Only adds: an asset of
the same name with other bytes refuses the run, and nothing already on the release is replaced or removed.

Optional plan parts (added for the withdrawn 0.1.12 edge snaps, owner approval 2026-12-25; a plan without them behaves as before):
  debs.<arch>.release      the release the first-party .deb is downloaded from, when it is not the plan's release (only its install paths are used)
  artifacts[].assertion_asset   the Snap Store's snap-revision assertion of that revision, fetched over TLS from api.snapcraft.io by the file's
                           sha3-384, its headers checked to name the same snap, revision and size (the signature is kept, not verified here:
                           `snap ack` or snapd verifies it against Canonical's account key); put on the release as the Store's record
  artifacts[].about        the application's component record inside the snap (about.json): its source and UI commits must be application
                           sources of the plan and each component under a source-obligation licence family must be covered (`covers`) by an
                           application or component source, and its build.platform must be the plan's architecture; otherwise the run
                           refuses. A snap read for any of these parts must also name the plan's snap, version and architecture in
                           meta/snap.yaml. Embedded archives, notices and about.json are read from a snap, an AppImage or a .deb
  artifacts[].kind "deb"   the application's own .deb as a published bundle: its payload is first-party (the control file must give the plan's
                           version and architecture); with `embedded`, the build machine's libraries inside its sidecar join its inventory
  artifacts[].first_party_paths   {path: evidence}: application install paths the first-party .deb does not have; only an unresolved file at
                           exactly that path is taken, as first-party (a path that is not one refuses)
  artifacts[].embedded     archives inside the bundle whose members came from the build machine (a PyInstaller executable: the shared
                           libraries it collected, such as the GCC runtime). Each top-level library is matched like an AppImage file (by bytes or
                           ELF build ID against the archive's .deb files published before the build); its package joins the inventory's
                           packages (embedded_in) and so its exact source joins the index. not_from_ubuntu names a library that is a
                           component of the application's own notices instead (with the reason); any other unmatched library is unresolved.
  artifacts[].notices_asset     a tar of the licence notices inside the bundle (the application's Licenses folder; each package's copyright,
                           NOTICE, COPYING and LICENSE files; doc-directory links)
  archive_notices          (true) the notices tar also holds, for each inventoried package whose notice the bundle lacks, the copyright file of
                           the archive's .deb of that exact version, or of the package its doc directory links to at the same source version
                           (archive-copyright/; the inventory's archive_notices lists them); one that cannot be found refuses the run
  application_sources      `git archive` (tar) of exact commits, each checked against its pinned sha256 (made again the same way to verify)
  component_sources        exact-version upstream source files of application components, each checked against the registry's sha256
  app_sources_index, map_asset, sums_asset   the index of those, the map of every Store revision and architecture to its files, and SHA256SUMS

Nothing staged may be a binary package or executable: stage refuses an ELF, squashfs, ar (.deb) or installer file.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packaging" / "sbom"))
import linux_bundle_inventory as L  # noqa: E402
import ubuntu_archive as A  # noqa: E402
import ubuntu_sources as U  # noqa: E402

SCHEMA = "redevops.linux-sources-backfill/1"
MAX_ASSETS = 1000
SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
DOWNLOAD_HOSTS = ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com", "api.snapcraft.io",
                  "canonical-lgw01.cdn.snapcraftcontent.com", "snapcraftcontent.com")
#: registries an application component's source file may come from (each checked against the sha256 the registry publishes)
COMPONENT_HOSTS = ("static.crates.io", "files.pythonhosted.org")
#: the first bytes of what must never be staged: ELF, squashfs (a snap), ar (a .deb), and installer suffixes
BINARY_MAGIC = (b"\x7fELF", b"hsqs", b"sqsh", b"!<arch>\n", b"MZ")
BINARY_SUFFIXES = (".snap", ".deb", ".appimage", ".dmg", ".exe", ".msi", ".rpm", ".pkg", ".msix", ".so")
#: what a plan may name: the bundles linux_bundle_inventory.py inventories, and the application's own .deb (its payload is first-party; what it
#: carries from the build machine is inside the sidecar, read by `embedded`)
KINDS = (*L.KINDS, "deb")
PLATFORM = {"amd64": "linux-x86-64", "arm64": "linux-arm64"}
#: the licence families whose binary distribution carries a source obligation (as packaging/sbom/generate_source_offer.py COPYLEFT)
COPYLEFT = re.compile(r"\b(?:AGPL|LGPL|GPL|MPL|EPL|CPL|CDDL|MS-RL|EUPL|OSL)|Commons[- ]Clause|General Public License|Mozilla Public", re.I)
#: licence and notice files a bundle carries: the application's Licenses folders, and each package's copyright, NOTICE, COPYING and LICENSE files
NOTICE_FILE = re.compile(r"usr/lib/[^/]+/Licenses/.+|usr/share/(?:doc|icons)/[^/]+/(?:copyright|NOTICE[^/]*|COPYING[^/]*|LICEN[CS]E[^/]*)")
NOTICE_DIR_LINK = re.compile(r"usr/share/doc/[^/]+")
PYI_MAGIC = b"MEI\014\013\012\013\016"
#: a Python extension module (a member of a wheel, listed in the application's own notices), not a library of the build machine
PY_EXTENSION = re.compile(r"\.(?:cpython-\d+[^/]*|abi3)\.so$")


class Refused(Exception):
    pass


def load_plan(path: Path) -> dict:
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    if plan.get("schema") != SCHEMA:
        raise Refused(f"the plan is not {SCHEMA}")
    names = [a["inventory_asset"] for a in plan["artifacts"]] + [plan["index_asset"]]
    names += [a[k] for a in plan["artifacts"] for k in ("notices_asset", "assertion_asset") if a.get(k)]
    names += [s["asset"] for k in ("application_sources", "component_sources") for s in plan.get(k) or []]
    names += [plan[k] for k in ("app_sources_index", "map_asset", "sums_asset") if plan.get(k)]
    if len(set(names)) != len(names) or not all(SAFE.match(n) for n in names):
        raise Refused("inventory and index asset names must be unique and plain")
    if (plan.get("application_sources") or plan.get("component_sources")) and not plan.get("app_sources_index"):
        raise Refused("application or component sources need app_sources_index")
    for s in (plan.get("application_sources") or []) + (plan.get("component_sources") or []):
        if not re.fullmatch(r"[0-9a-f]{64}", str(s.get("sha256"))):
            raise Refused(f"{s.get('asset')}: a pinned sha256 is required")
    for s in plan.get("application_sources") or []:
        if not re.fullmatch(r"[0-9a-f]{40}", str(s.get("commit"))) or not str(s.get("url", "")).startswith("https://github.com/"):
            raise Refused(f"{s.get('asset')}: a full commit and a https://github.com/ repository are required")
    for a in plan["artifacts"]:
        if a["kind"] not in KINDS or a["arch"] not in L.ARCHES or not re.fullmatch(r"[0-9a-f]{64}", str(a.get("sha256"))):
            raise Refused(f"{a.get('name')}: kind, arch and sha256 are required")
    return plan


def _download(url: str, hosts=DOWNLOAD_HOSTS, accept: str | None = None) -> bytes:
    host = urllib.parse.urlparse(url).hostname or ""
    if urllib.parse.urlparse(url).scheme != "https" or not any(host == h or host.endswith("." + h) for h in hosts):
        raise Refused(f"refusing to download from {host}")
    headers = dict(U.UA, **({"Accept": accept} if accept else {}))
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=900) as r:
        return r.read()


def fetch(plan: dict, arch: str, out: Path, download=_download) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    got = []
    wanted = [dict(plan["debs"][arch], name=plan["debs"][arch]["asset"], from_="release-asset")] + \
        [dict(a, from_=a["from"]) for a in plan["artifacts"] if a["arch"] == arch]
    for a in wanted:
        if a["from_"] == "release-asset":
            url = f"https://github.com/{plan['repository']}/releases/download/{a.get('release') or plan['release_tag']}/{a['name']}"
        elif a["from_"] == "snap-store":
            url = a["url"]
        else:
            raise Refused(f"{a['name']}: unknown origin {a['from_']}")
        data = download(url)
        if hashlib.sha256(data).hexdigest() != a["sha256"] or len(data) != a["size"]:
            raise Refused(f"{a['name']}: the downloaded file is not the published one (sha256 or size)")
        if a.get("sha3_384") and hashlib.sha3_384(data).hexdigest() != a["sha3_384"]:
            raise Refused(f"{a['name']}: not the Snap Store's revision {a.get('revision')} (sha3-384)")
        p = out / a["name"]
        p.write_bytes(data)
        got.append(p)
        if a.get("assertion_asset"):
            got.append(store_assertion(a, data, out, download))
    return got


def _assertion_headers(text: str) -> dict:
    head = text.split("\n\n", 1)[0]
    return dict(line.split(": ", 1) for line in head.splitlines() if ": " in line and not line.startswith(" "))


def store_assertion(a: dict, data: bytes, out: Path, download=_download) -> Path:
    """The Snap Store's snap-revision assertion of these bytes (looked up by their sha3-384), which must name the plan's snap, revision and size."""
    digest = base64.urlsafe_b64encode(hashlib.sha3_384(data).digest()).decode().rstrip("=")
    text = download(f"https://api.snapcraft.io/v2/assertions/snap-revision/{digest}", accept="application/x.ubuntu.assertion").decode("utf-8")
    h = _assertion_headers(text)
    snap_id = re.search(r"/download/([A-Za-z0-9]+)_\d+\.snap$", a.get("url", ""))
    want = {"type": "snap-revision", "authority-id": "canonical", "snap-sha3-384": digest, "snap-revision": str(a.get("revision")),
            "snap-size": str(len(data)), "snap-id": snap_id.group(1) if snap_id else None}
    bad = sorted(k for k, v in want.items() if h.get(k) != v)
    if bad:
        raise Refused(f"{a['name']}: the Store's snap-revision assertion does not match the plan ({', '.join(bad)})")
    p = out / a["assertion_asset"]
    p.write_text(text, encoding="utf-8")
    return p


def pyinstaller_members(data: bytes) -> list[tuple[str, str, bytes]]:
    """[(name, typecode, bytes)] of the archive a PyInstaller executable carries at its end (the CArchive: a cookie, then a table of contents)."""
    cookie = struct.Struct("!8sIIii64s")
    i = data.rfind(PYI_MAGIC)
    if i < 0 or i + cookie.size > len(data):
        raise Refused("not a PyInstaller executable (no archive cookie)")
    _, pkg_len, toc, toc_len, _, _ = cookie.unpack_from(data, i)
    start = i + cookie.size - pkg_len
    pos, end = start + toc, start + toc + toc_len
    if start < 0 or end > len(data):
        raise Refused("the PyInstaller archive's table of contents is out of bounds")
    out = []
    while pos < end:
        elen, dpos, clen, ulen, cflag, tc = struct.unpack_from("!IIIIBc", data, pos)
        if elen < 18:
            raise Refused("a malformed PyInstaller table-of-contents entry")
        name = data[pos + 18:pos + elen].rstrip(b"\0").decode("utf-8")
        pos += elen
        blob = data[start + dpos:start + dpos + clen]
        if cflag:
            blob = zlib.decompress(blob)
        if len(blob) != ulen:
            raise Refused(f"{name}: the PyInstaller archive gives another size")
        out.append((name, tc.decode("ascii", "replace"), blob))
    return out


def embedded_inventory(root: Path, spec: dict, arch: str, built_before: datetime, cache: Path, names, tools: dict | None = None,
                       resolve=A.resolve) -> dict:
    """The build machine's libraries inside an archive of the bundle (spec: {path, format: pyinstaller, not_from_ubuntu: {name: why}}): every
    top-level shared library that is not a Python extension module, matched to the exact Ubuntu package version as an AppImage file is."""
    if spec.get("format") != "pyinstaller":
        raise Refused(f"{spec.get('path')}: unknown embedded format {spec.get('format')!r}")
    container = root / spec["path"]
    data = container.read_bytes()
    allowed = spec.get("not_from_ubuntu") or {}
    tools = tools or L.load_tools()
    with tempfile.TemporaryDirectory(prefix="embedded-") as td:
        lib = Path(td)
        picked = []
        for name, tc, blob in pyinstaller_members(data):
            if tc == "b" and "/" not in name and name.startswith("lib") and ".so" in name and not PY_EXTENSION.search(name):
                (lib / name).write_bytes(blob)
                picked.append(name)
        entries = L.walk(lib)
        fp = ({}, {}, {})
        idx = resolve(entries, "appimage", arch, fp, tools, built_before, names, {}, cache)
        body = L.classify(entries, "appimage", arch, fp, idx, tools, lib)
    prefix = spec["path"] + "!"
    files, unresolved, attributed = [], [], []
    for r in body["files"]:
        r = dict(r, path=prefix + r["path"])
        name = r["path"][len(prefix):]
        if r.get("origin") == "unresolved" and name in allowed:
            r.pop("why", None)
            r["origin"], r["component"] = "application-component", allowed[name]
            attributed.append(name)
        elif r.get("origin") == "unresolved":
            unresolved.append(r["path"])
        files.append(r)
    packages = [dict(pk, files=[prefix + f for f in pk["files"]], embedded_in=spec["path"]) for pk in body["packages"]]
    extra = sorted(set(allowed) - set(attributed))
    if extra:
        raise Refused(f"{spec['path']}: not_from_ubuntu names {extra}, which are not unmatched libraries of the archive (the plan is stale)")
    return {"in": spec["path"], "format": "pyinstaller", "sha256": L.sha256_bytes(data), "libraries": sorted(picked), "files": files,
            "packages": packages, "unresolved": unresolved}


def _deb_control_and_doc(path: Path, package: str) -> tuple[dict, dict]:
    """(control fields, {path: bytes or ("link", target)} of usr/share/doc/<package>/copyright and of the doc directory itself if a link)."""
    control, doc = {}, {}
    for name, blob in L._ar_members(path.read_bytes()):
        if name.startswith("control.tar"):
            with L._untar(name, blob) as t:
                for m in t.getmembers():
                    if m.name.removeprefix("./") == "control":
                        control = L.parse_control(t.extractfile(m).read().decode("utf-8", "replace"))
        elif name.startswith("data.tar"):
            want = (f"usr/share/doc/{package}/copyright", f"usr/share/doc/{package}")
            with L._untar(name, blob) as t:
                for m in t.getmembers():
                    rel = m.name.removeprefix("./").lstrip("/")
                    if rel in want:
                        doc[rel] = ("link", m.linkname) if m.issym() else (t.extractfile(m).read() if m.isfile() else None)
    return control, doc


def archive_notices(inv: dict, cache: Path, root: Path | None = None, built_before: datetime | None = None,
                    publications=A.binary_publications, download=A.download_deb) -> tuple[list[tuple[str, bytes]], list[dict]]:
    """For every package of the inventory whose licence notice the bundle does not carry: its copyright file from the archive's own .deb of that
    exact version (downloaded, sha256-checked against its publishing record, while the bundle was inventoried). A package whose doc directory
    is a link to another package's (libstdc++6 -> gcc-14-base) gets that package's copyright, from its .deb of the same source version, fetched
    and checked the same way. A copyright file that cannot be found refuses the run. Returns the files to add and one record per package."""
    debs: dict = {}
    for d in sorted(cache.glob("*.deb")) if cache.is_dir() else []:
        parts = d.name.removesuffix(".deb").split("_")
        if len(parts) == 3:
            debs.setdefault(parts[0], []).append((parts[2], d))

    def find(pkg: str, version: str | None, arch: str, source_version: str | None = None):
        for file_arch, d in debs.get(pkg, []):
            if file_arch not in (arch, "all"):
                continue
            control, doc = _deb_control_and_doc(d, pkg)
            src, srcver = L.source_of(control)
            if (version is None or control.get("Version") == version) and (source_version is None or srcver == source_version):
                return d, doc
        return None

    files, records, seen = [], [], set()
    for pk in inv.get("packages") or []:
        arch = pk.get("architecture") or inv["artifact"]["arch"]
        if pk.get("notice") or (root is not None and (root / f"usr/share/doc/{pk['package']}/copyright").is_file()):
            continue
        key = (pk["package"], pk["version"], arch)
        if key in seen:
            continue
        seen.add(key)
        rec = {"package": pk["package"], "version": pk["version"], "architecture": arch, "embedded_in": pk.get("embedded_in")}
        hit = find(pk["package"], pk["version"], arch)
        if hit is None:
            raise Refused(f"{pk['package']} {pk['version']}: its .deb is not in the inventory's download cache (it was matched from it)")
        d, doc = hit
        owner, body = pk["package"], doc.get(f"usr/share/doc/{pk['package']}/copyright")
        link = doc.get(f"usr/share/doc/{pk['package']}")
        if not isinstance(body, bytes) and isinstance(link, tuple) and "/" not in link[1].strip("/"):
            owner = link[1].strip("/")
            hit = find(owner, None, arch, pk["source_version"])
            if hit is None and built_before is not None:
                for pub in publications(owner, arch, built_before):
                    if pub["source_version"] == pk["source_version"]:
                        dl = download(pub, cache)
                        debs.setdefault(owner, []).append((dl.name.removesuffix(".deb").split("_")[-1], dl))
                        hit = find(owner, None, arch, pk["source_version"])
                        break
            body = hit[1].get(f"usr/share/doc/{owner}/copyright") if hit else None
            if hit:
                d = hit[0]
        if not isinstance(body, bytes):
            raise Refused(f"{pk['package']} {pk['version']}: no copyright file in its .deb or in the package its doc directory links to ({owner})")
        where = f"archive-copyright/{pk['package']}_{pk['version'].replace(':', '%3a')}_{arch}/copyright"
        files.append((where, body))
        rec.update(result="added", path=where, sha256=L.sha256_bytes(body), deb=d.name, **({"copyright_of": owner} if owner != pk["package"] else {}))
        records.append(rec)
    return files, records


def notices_tar(root: Path, dest: Path, extra: list[tuple[str, bytes]] = ()) -> list[str]:
    """A reproducible tar (sorted, owner 0, mtime 0) of the licence notices inside the bundle: every file under a Licenses folder of usr/lib, each
    package's copyright, NOTICE, COPYING and LICENSE files under usr/share/doc and usr/share/icons, and every doc-directory link (a link stays
    a link, so a package whose notices live in another package's directory still says where). `extra`: (path, bytes) added after them, such as
    the archive's copyright files of packages whose notice the bundle lacks (archive-copyright/...)."""
    picked = [e for e in L.walk(root) if NOTICE_FILE.fullmatch(e["path"]) or (e["type"] == "symlink" and NOTICE_DIR_LINK.fullmatch(e["path"]))]
    if not picked:
        raise Refused("no licence notices in the bundle")
    names = {e["path"] for e in picked}
    for path, _ in extra:
        if path in names or not path.startswith("archive-copyright/"):
            raise Refused(f"{path}: an added notice must be under archive-copyright/ and new")
        names.add(path)
    with tarfile.open(dest, "w", format=tarfile.PAX_FORMAT) as t:
        def info(path):
            ti = tarfile.TarInfo(path)
            ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = 0, 0, 0, "", ""
            return ti
        for e in sorted(picked, key=lambda e: e["path"]):
            ti = info(e["path"])
            if e["type"] == "symlink":
                ti.type, ti.linkname, ti.mode = tarfile.SYMTYPE, e["target"], 0o777
                t.addfile(ti)
            else:
                data = (root / e["path"]).read_bytes()
                ti.size, ti.mode = len(data), 0o644
                t.addfile(ti, io.BytesIO(data))
        for path, data in sorted(extra):
            ti = info(path)
            ti.size, ti.mode = len(data), 0o644
            t.addfile(ti, io.BytesIO(data))
    return [e["path"] for e in picked] + [p for p, _ in extra]


def _snap_yaml(text: str) -> dict:
    """name, version and architectures of meta/snap.yaml (the top-level keys only; standard library)."""
    out, key = {"architectures": []}, None
    for line in text.splitlines():
        m = re.match(r"^([a-z][a-z0-9-]*):\s*(.*)$", line)
        if m:
            key = m.group(1)
            if key in ("name", "version"):
                out[key] = m.group(2).strip().strip("'\"")
            elif key == "architectures" and m.group(2).strip().startswith("["):
                out[key] = [x.strip().strip("'\"") for x in m.group(2).strip()[1:-1].split(",") if x.strip()]
        elif key == "architectures" and re.match(r"^\s*-\s*(\S+)", line):
            out[key].append(re.match(r"^\s*-\s*(\S+)", line).group(1).strip("'\""))
    return out


def identity_problems(plan: dict, a: dict, root: Path) -> list[str]:
    """The snap must say it is the plan's snap, version and architecture (meta/snap.yaml), so a plan that swaps revisions refuses."""
    y = _snap_yaml((root / "meta" / "snap.yaml").read_text(encoding="utf-8"))
    name = re.match(r"^([a-z0-9-]+)_", a["name"])
    out = []
    if name and y.get("name") != name.group(1):
        out.append(f"meta/snap.yaml names {y.get('name')!r}, the plan {name.group(1)!r}")
    if y.get("version") != plan["version"]:
        out.append(f"meta/snap.yaml gives version {y.get('version')!r}, the plan {plan['version']!r}")
    if y.get("architectures") != [a["arch"]]:
        out.append(f"meta/snap.yaml gives architectures {y.get('architectures')}, the plan [{a['arch']}]")
    return out


def coverage_problems(plan: dict, a: dict, root: Path) -> list[str]:
    """The bundle's own component record (a["about"]: the application's about.json) against the plan: the source commit and the Projects UI
    commit it records must be application sources of the plan, and every component it lists under a source-obligation licence family must be
    covered (`covers`) by an application or component source of the plan. A component the plan does not cover refuses the run."""
    about = json.loads((root / a["about"]).read_text(encoding="utf-8"))
    srcs = (plan.get("application_sources") or []) + (plan.get("component_sources") or [])
    commits = {s.get("commit") for s in plan.get("application_sources") or []}
    out = []
    build = about.get("build") or {}
    for what, commit in (("build.source.commit", (build.get("source") or {}).get("commit")),
                         ("build.ui_bundle.pin.source_commit", ((build.get("ui_bundle") or {}).get("pin") or {}).get("source_commit"))):
        if commit not in commits:
            out.append(f"{a['about']}: {what} {commit} is not an application source of the plan")
    if a.get("arch") and build.get("platform") != PLATFORM.get(a["arch"]):
        out.append(f"{a['about']}: build.platform {build.get('platform')!r} is not the plan's {a['arch']}")
    if (build.get("source") or {}).get("dirty_files") != 0:
        out.append(f"{a['about']}: the build was made from a tree with uncommitted files")
    covered = {(c[0], c[1]) for s in srcs for c in s.get("covers") or []}
    listed = {(c.get("name"), c.get("version")) for c in (about.get("notices") or {}).get("components") or []}
    for c in (about.get("notices") or {}).get("components") or []:
        if COPYLEFT.search(str(c.get("declared") or "")) and (c.get("name"), c.get("version")) not in covered:
            out.append(f"{c.get('name')} {c.get('version')} ({c.get('declared')}): no exact source in the plan")
    out += [f"the plan covers {n} {v}, which {a['about']} does not list" for n, v in sorted(covered - listed)]
    return out


def first_party_paths(inv: dict, paths: dict) -> None:
    """Install paths of the application that the first-party .deb of the plan does not have (a binary added in a later version), each with the
    evidence the plan gives: an unresolved regular file at exactly that path becomes first-party (match "plan path"). A path that is not an
    unresolved file of the bundle refuses (the plan is stale), so nothing else can be attributed this way."""
    by_path = {f["path"]: f for f in inv["files"]}
    for path, why in sorted(paths.items()):
        f = by_path.get(path)
        if f is None or f.get("origin") != "unresolved" or f.get("type") != "file" or path not in inv["unresolved"]:
            raise Refused(f"{path}: first_party_paths names a path that is not an unresolved file of the bundle (the plan is stale)")
        f.pop("why", None)
        f.update(origin="first-party", match="plan path", evidence=why)
        inv["unresolved"].remove(path)
    inv["first_party_paths"] = dict(sorted(paths.items()))


def unpack(path: Path, kind: str, root: Path) -> None:
    """The bundle's file tree: a snap's squashfs, an AppImage's squashfs (behind its runtime), or a .deb's data archive."""
    if kind == "snap":
        L.unsquash(path, 0, root)
    elif kind == "appimage":
        L.unsquash(path, L.runtime_facts(path)["offset"], root)
    elif kind == "deb":
        members = [(n, b) for n, b in L._ar_members(path.read_bytes()) if n.startswith("data.tar")]
        if len(members) != 1:
            raise Refused(f"{path.name}: expected one data archive, found {len(members)}")
        root.mkdir(parents=True)
        with L._untar(*members[0]) as t:
            t.extractall(root, filter="data")
    else:
        raise Refused(f"{path.name}: cannot unpack a {kind}")


def deb_inventory(path: Path, arch: str, root: Path, plan: dict) -> dict:
    """The application's own .deb: every file of its payload is first-party (the .deb is what the application's build produces; its Ubuntu
    dependencies are installed by the system, not shipped). What it carries from the build machine is inside the sidecar (`embedded`)."""
    d = L.read_deb(path)
    if d["version"] != plan["version"] or d["architecture"] != arch:
        raise Refused(f"{path.name}: the .deb says version {d['version']} for {d['architecture']}, the plan {plan['version']} for {arch}")
    files = []
    for e in L.walk(root):
        rec = {"path": e["path"], "type": e["type"]}
        if e["type"] == "symlink":
            rec.update(target=e["target"], origin="link")
        else:
            rec.update(sha256=e["sha256"], size=e["size"], origin="first-party", match="the application's own .deb")
            if e.get("build_id"):
                rec["build_id"] = e["build_id"]
        files.append(rec)
    return {"schema": L.SCHEMA, "artifact": {"name": path.name, "sha256": L.sha256_file(path), "size": path.stat().st_size, "kind": "deb", "arch": arch},
            "resolver": "deb-payload", "package": {"name": d["package"], "version": d["version"], "architecture": d["architecture"]},
            "files": files, "packages": [], "tools": [], "unresolved": [], "sources": []}


def inventory(plan: dict, arch: str, directory: Path, out: Path, names, cache: Path, scan=A.scan, embedded=embedded_inventory) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    deb = directory / plan["debs"][arch]["asset"]
    written = []
    for a in plan["artifacts"]:
        if a["arch"] != arch:
            continue
        when = datetime.fromisoformat(a["built_before"])
        with tempfile.TemporaryDirectory(prefix="bundle-") as td:
            root = None
            if a.get("embedded") or a.get("notices_asset") or a.get("about") or a["kind"] == "deb":
                root = Path(td) / "root"
                unpack(directory / a["name"], a["kind"], root)
                probs = (identity_problems(plan, a, root) if a["kind"] == "snap" else []) + (coverage_problems(plan, a, root) if a.get("about") else [])
                if probs:
                    raise Refused(f"{a['name']}: " + "; ".join(probs[:10]))
            if a["kind"] == "deb":
                inv = deb_inventory(directory / a["name"], arch, root, plan)
            else:
                inv = scan(directory / a["name"], a["kind"], arch, deb, when, cache, bool(a.get("first_party_by_path")), root, names)
            if inv["artifact"]["sha256"] != a["sha256"]:
                raise Refused(f"{a['name']}: the inventory is of another file")
            if a.get("first_party_paths"):
                first_party_paths(inv, a["first_party_paths"])
            if a.get("embedded"):
                inv["embedded"] = []
                for spec in a["embedded"]:
                    emb = embedded(root, spec, arch, when, cache, names)
                    inv["packages"] = sorted(inv["packages"] + emb["packages"], key=lambda p: (p["package"], p["architecture"] or "", p.get("embedded_in", "")))
                    inv["unresolved"] = sorted(inv["unresolved"] + emb["unresolved"])
                    inv["embedded"].append({k: v for k, v in emb.items() if k != "packages"})
                inv["sources"] = L.sources_of(inv)
            if a.get("notices_asset"):
                extra = []
                if plan.get("archive_notices"):
                    extra, records = archive_notices(inv, cache, root, when)
                    inv["archive_notices"] = records
                    print(f"  notices: {len(records)} copyright files added from the archive's .debs, for packages the bundle carries no notice of")
                notices_tar(root, out / a["notices_asset"], extra)
        if a.get("assertion_asset"):
            shutil.copyfile(directory / a["assertion_asset"], out / a["assertion_asset"])
        p = out / a["inventory_asset"]
        p.write_text(json.dumps(inv, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        written.append(p)
        print(f"{a['name']}: {len(inv['packages'])} packages from {len(inv['sources'])} source packages; unresolved {len(inv['unresolved'])}")
        for e in inv.get("embedded", []):
            print(f"  inside {e['in']}: {', '.join(e['libraries'])}")
        for pk in inv["packages"]:
            if pk.get("embedded_in"):
                print(f"  embedded: {pk['package']}={pk['version']} (source {pk['source']} {pk['source_version']})")
        for u in inv["unresolved"]:
            print(f"UNRESOLVED: {a['name']}: {u}")
    return written


def extra_sources(plan: dict, out: Path, download=_download, archive=U.git_archive) -> Path | None:
    """The plan's application sources (`git archive` of exact commits) and component sources (registry files), each checked against its pinned
    sha256, and their index. None when the plan has neither."""
    apps, comps = plan.get("application_sources") or [], plan.get("component_sources") or []
    if not apps and not comps:
        return None
    out.mkdir(parents=True, exist_ok=True)
    files = []
    for s in apps:
        data = archive(s["url"], s["commit"], s["asset"])
        if hashlib.sha256(data).hexdigest() != s["sha256"]:
            raise Refused(f"{s['asset']}: the git archive of {s['commit'][:12]} is not the pinned bytes")
        (out / s["asset"]).write_bytes(data)
        files.append({"asset": s["asset"], "kind": "git-archive", "name": s["name"], "url": s["url"], "commit": s["commit"],
                      "sha256": s["sha256"], "size": len(data), "role": s.get("role"), "evidence": s.get("evidence")})
    for s in comps:
        data = download(s["url"], COMPONENT_HOSTS)
        if hashlib.sha256(data).hexdigest() != s["sha256"]:
            raise Refused(f"{s['asset']}: not the registry's file (sha256)")
        (out / s["asset"]).write_bytes(data)
        files.append({"asset": s["asset"], "kind": "registry-file", "name": s["component"], "version": s["version"], "licence": s["licence"],
                      "url": s["url"], "sha256": s["sha256"], "size": len(data), "evidence": s.get("evidence")})
    index = {"schema": "redevops.application-sources/1", "release_tag": plan["release_tag"], "version": plan["version"], "files": files}
    p = out / plan["app_sources_index"]
    p.write_text(json.dumps(index, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return p


def is_binary(path: Path) -> bool:
    with open(path, "rb") as f:
        head = f.read(8)
    return path.name.lower().endswith(BINARY_SUFFIXES) or any(head.startswith(m) for m in BINARY_MAGIC)


def stage(plan: dict, inventories: Path, sources: Path, into: Path, extras: Path | None = None) -> list[str]:
    """inventories/<inventory_asset> for every bundle, sources/<index_asset> and every file it names: copied into `into`, checked.
    Only attribution is required here (no unresolved file). The distribution checks of linux_bundle_inventory.problems() are not applied:
    they judge what a NEW build must carry (each package's own copyright file, packages not to ship such as libjbig0), and the published
    bytes cannot change - what this run adds to the release is their exact sources and inventories, which is what it can add.
    With the optional plan parts: each bundle's notices tar and Store assertion, the application and component sources (extras/, checked
    against the plan's pins), the map and SHA256SUMS. Nothing staged may be a binary package or executable."""
    if into.exists() and any(into.iterdir()):
        raise Refused(f"{into.name} is not empty")
    into.mkdir(parents=True, exist_ok=True)
    invs = []
    for a in plan["artifacts"]:
        p = inventories / a["inventory_asset"]
        inv = json.loads(p.read_text(encoding="utf-8"))
        if inv.get("schema") != L.SCHEMA or inv["artifact"]["sha256"] != a["sha256"]:
            raise Refused(f"{p.name}: not the inventory of {a['name']}")
        if inv.get("unresolved"):
            raise Refused(f"{p.name}: {len(inv['unresolved'])} files are not attributed")
        invs.append(inv)
        shutil.copyfile(p, into / p.name)
        for k in ("notices_asset", "assertion_asset"):
            if a.get(k):
                shutil.copyfile(inventories / a[k], into / a[k])
    index_path = sources / plan["index_asset"]
    index = json.loads(index_path.read_text(encoding="utf-8"))
    probs = U.verify(index, sources, invs)
    if probs:
        raise Refused("; ".join(probs[:5]))
    shutil.copyfile(index_path, into / index_path.name)
    for p in index["packages"]:
        for f in p["files"]:
            if not SAFE.match(f["asset"]):
                raise Refused(f"{f['asset']}: not a plain asset name")
            if (into / f["asset"]).exists():
                if L.sha256_file(into / f["asset"]) != f["sha256"]:
                    raise Refused(f"{f['asset']}: the name of another staged file")
                continue                                              # the same file, needed by two source packages
            shutil.copyfile(sources / f["asset"], into / f["asset"])
    app_index = None
    if plan.get("app_sources_index"):
        if extras is None:
            raise Refused("the plan has application or component sources: --extras is required")
        app_index = json.loads((extras / plan["app_sources_index"]).read_text(encoding="utf-8"))
        pins = {s["asset"]: s["sha256"] for k in ("application_sources", "component_sources") for s in plan.get(k) or []}
        got = {f["asset"]: f for f in app_index["files"]}
        if set(got) != set(pins):
            raise Refused(f"the application sources index does not list exactly the plan's files: {sorted(set(got) ^ set(pins))[:5]}")
        for name, sha in pins.items():
            f = extras / name
            if L.sha256_file(f) != sha or got[name]["sha256"] != sha or f.stat().st_size != got[name]["size"]:
                raise Refused(f"{name}: not the pinned bytes")
            if (into / name).exists():
                raise Refused(f"{name}: the name of another staged file")
            shutil.copyfile(f, into / name)
        if (into / plan["app_sources_index"]).exists():
            raise Refused(f"{plan['app_sources_index']}: the name of another staged file")
        shutil.copyfile(extras / plan["app_sources_index"], into / plan["app_sources_index"])
    for k in ("map_asset", "sums_asset"):
        if plan.get(k) and (into / plan[k]).exists():
            raise Refused(f"{plan[k]}: the name of another staged file")
    if plan.get("map_asset"):
        (into / plan["map_asset"]).write_text(json.dumps(source_map(plan, invs, index, app_index, into), indent=1, sort_keys=True) + "\n",
                                              encoding="utf-8")
    binaries = sorted(x.name for x in into.iterdir() if is_binary(x))
    if binaries:
        raise Refused(f"binary or executable files must not be published here: {binaries[:5]}")
    if plan.get("sums_asset"):
        lines = [f"{L.sha256_file(x)}  {x.name}\n" for x in sorted(into.iterdir(), key=lambda x: x.name)]
        (into / plan["sums_asset"]).write_text("".join(lines), encoding="utf-8")
    return sorted(x.name for x in into.iterdir())


def source_map(plan: dict, invs: list[dict], index: dict, app_index: dict | None, staged: Path) -> dict:
    """Every Store revision (or published file) and architecture, to its inventory, notices, Store assertion and the exact source files of each
    source package its inventory names; and the application and component sources, which every revision shares."""
    by_sha = {i["artifact"]["sha256"]: i for i in invs}
    rows = []
    for a in plan["artifacts"]:
        inv = by_sha[a["sha256"]]
        need = {(s["source"], s["version"]) for s in L.sources_of(inv)}
        pkgs = [{"source": p["source"], "version": p["version"], "origin": p["origin"], "assets": [f["asset"] for f in p["files"]],
                 "embedded": sorted({pk["embedded_in"] for pk in inv["packages"]
                                     if pk.get("embedded_in") and (pk["source"], pk["source_version"]) == (p["source"], p["version"])})}
                for p in index["packages"] if (p["source"], p["version"]) in need]
        row = {"artifact": a["name"], "kind": a["kind"], "arch": a["arch"], "sha256": a["sha256"], "size": a["size"],
               "inventory": {"asset": a["inventory_asset"], "sha256": L.sha256_file(staged / a["inventory_asset"])},
               "source_packages": sorted(pkgs, key=lambda p: (p["source"], p["version"]))}
        for k in ("revision", "sha3_384", "url", "built_before"):
            if a.get(k) is not None:
                row[k] = a[k]
        for k in ("notices_asset", "assertion_asset"):
            if a.get(k):
                row[k.removesuffix("_asset")] = {"asset": a[k], "sha256": L.sha256_file(staged / a[k])}
        rows.append(row)
    out = {"schema": "redevops.source-map/1", "release_tag": plan["release_tag"], "version": plan["version"], "label": plan.get("label"),
           "artifacts": rows, "source_index": {"asset": plan["index_asset"], "sha256": L.sha256_file(staged / plan["index_asset"])}}
    if app_index is not None:
        out["application_sources"] = {"index": {"asset": plan["app_sources_index"], "sha256": L.sha256_file(staged / plan["app_sources_index"])},
                                      "files": app_index["files"]}
    return out


def _assets(assets_jsonl: Path) -> dict:
    """{name: asset} from the release's assets, one JSON object per line (gh api --paginate .../assets --jq '.[]')."""
    out = {}
    for line in Path(assets_jsonl).read_text(encoding="utf-8").splitlines():
        if line.strip():
            a = json.loads(line)
            out[a["name"]] = a
    return out


def upload_plan(plan: dict, release_json: Path, assets_jsonl: Path, staged: Path) -> list[str]:
    raw = Path(release_json).read_text(encoding="utf-8").strip()
    if not raw:
        raise Refused("the release does not exist: this workflow only adds to a published release")
    doc = json.loads(raw)
    if doc.get("tag_name") != plan["release_tag"] or doc.get("draft"):
        raise Refused(f"the release is {doc.get('tag_name')} (draft: {doc.get('draft')}), the plan is for the published {plan['release_tag']}")
    have = _assets(assets_jsonl)
    todo, clash = [], []
    for p in sorted(staged.iterdir()):
        a = have.get(p.name)
        if a is None:
            todo.append(p.name)
            continue
        if a.get("digest") != "sha256:" + L.sha256_file(p):
            clash.append(p.name)
    if clash:
        raise Refused(f"assets already on the release with other bytes (nothing is replaced): {clash[:10]}")
    if len(have) + len(todo) > MAX_ASSETS:
        raise Refused(f"{len(have)} + {len(todo)} assets: more than a release holds ({MAX_ASSETS})")
    return todo


def published_problems(plan: dict, before: Path, after: Path, staged: Path) -> list[str]:
    b, a = _assets(before), _assets(after)
    out = []
    for name, asset in b.items():
        if name not in a or a[name].get("digest") != asset.get("digest"):
            out.append(f"{name}: an asset that was on the release before is changed or gone")
    for p in sorted(staged.iterdir()):
        got = a.get(p.name)
        if got is None:
            out.append(f"{p.name}: not on the release")
        elif got.get("digest") != "sha256:" + L.sha256_file(p):
            out.append(f"{p.name}: on the release with other bytes")
    extra = sorted(set(a) - set(b) - {p.name for p in staged.iterdir()})
    out += [f"{n}: on the release, but not a file this run staged" for n in extra]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--plan", required=True, type=Path)
    f.add_argument("--arch", required=True, choices=sorted(L.ARCHES))
    f.add_argument("--out", required=True, type=Path)
    i = sub.add_parser("inventory")
    i.add_argument("--plan", required=True, type=Path)
    i.add_argument("--arch", required=True, choices=sorted(L.ARCHES))
    i.add_argument("--dir", required=True, type=Path)
    i.add_argument("--out", required=True, type=Path)
    i.add_argument("--cache", type=Path, default=Path("deb-cache"))
    x = sub.add_parser("extra-sources")
    x.add_argument("--plan", required=True, type=Path)
    x.add_argument("--out", required=True, type=Path)
    s = sub.add_parser("stage")
    s.add_argument("--plan", required=True, type=Path)
    s.add_argument("--inventories", required=True, type=Path)
    s.add_argument("--sources", required=True, type=Path)
    s.add_argument("--extras", type=Path)
    s.add_argument("--into", required=True, type=Path)
    u = sub.add_parser("upload-plan")
    u.add_argument("--plan", required=True, type=Path)
    u.add_argument("--release-json", required=True, type=Path)
    u.add_argument("--assets", required=True, type=Path)
    u.add_argument("--staged", required=True, type=Path)
    c = sub.add_parser("published-check")
    c.add_argument("--plan", required=True, type=Path)
    c.add_argument("--before", required=True, type=Path)
    c.add_argument("--after", required=True, type=Path)
    c.add_argument("--staged", required=True, type=Path)
    a = ap.parse_args(argv)
    try:
        plan = load_plan(a.plan)
        if a.cmd == "fetch":
            for p in fetch(plan, a.arch, a.out):
                print(f"{p.name}: digest checked")
        elif a.cmd == "inventory":
            names = L.host_index(Path("/"), a.arch) if Path("/var/lib/dpkg/status").is_file() else None
            written = inventory(plan, a.arch, a.dir, a.out, names, a.cache)
            if any(json.loads(p.read_text())["unresolved"] for p in written if p.suffix == ".json"):
                return 1
        elif a.cmd == "extra-sources":
            idx = extra_sources(plan, a.out)
            print(f"application and component sources: {'none in the plan' if idx is None else idx.name}")
        elif a.cmd == "stage":
            names = stage(plan, a.inventories, a.sources, a.into, a.extras if a.extras and a.extras.is_dir() else None)
            print(f"staged {len(names)} files")
        elif a.cmd == "upload-plan":
            for n in upload_plan(plan, a.release_json, a.assets, a.staged):
                print(n)
        else:
            probs = published_problems(plan, a.before, a.after, a.staged)
            for p in probs:
                print(f"PROBLEM: {p}")
            return 1 if probs else 0
    except (Refused, L.Refused, U.Refused, OSError, ValueError, KeyError, zlib.error, struct.error, tarfile.TarError, subprocess.CalledProcessError) as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
