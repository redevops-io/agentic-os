#!/usr/bin/env python3
"""Put a copy of every staged Ubuntu package's licence notice (its Debian copyright file) where nothing later in the snap build deletes it.
Standard library only (plus apt-get for a notice the staged .deb files do not carry).

  package_notices.py snap --root PART_INSTALL_DIR --debs STAGED_DEBS_DIR --notice-debs DIR [--removed-packages FILE]

Why: the snap's own usr/share/doc/<package>/copyright does not survive the build for every package that ships files.
  * The gnome extension adds the gpu-2404 cleanup part (canonical/gpu-snap bin/gpu-2404-cleanup). At prime time it deletes from the snap every
    path the mesa-2404 content snap lists, documentation included (usr/share/doc/libsensors-config/copyright, usr/share/doc/libatomic1, ...),
    while files of the same package that mesa-2404 does not list stay (libsensors-config's etc/sensors3.conf, libatomic.so.1 on amd64).
  * It then deletes every dangling link: a package whose usr/share/doc/<package> is a link to the directory of another binary package of the
    same source (Debian policy 12.5) loses it when that package is not staged (libncurses6 -> libtinfo6, which is in core24).
So for every staged package this writes <package_notice_dir>/<package>/copyright (packaging/source-offer/linux-bundle-tools.json, the snap's
'package_notice_dir', inside usr/share/doc/railsapps, which the cleanup lists do not name):
  * the package's own usr/share/doc/<package>/copyright from its staged .deb; or
  * when its documentation directory is a link to package T's: T's copyright, from T's staged .deb, or else from T's .deb downloaded with
    `apt-get download T=<version>` into --notice-debs, refused unless T is built from the same source package and source version.
The inventory (linux_bundle_inventory.py scan --notice-debs DIR) accepts exactly these bytes at that path and nothing else, so a package
without its notice is still refused. A package that bundle_prune.py removed whole (--removed-packages) gets no copy. Identical files cost no
space in the snap: mksquashfs stores duplicate files once.
Exit codes: 0 every staged package has its copy; 3 some have none (listed; the inventory then refuses any of them that ships files);
2 refused (bad input, or any error: a failure is never reported as missing notices).
"""
from __future__ import annotations

import argparse
import os
import posixpath
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import linux_bundle_inventory as inv_mod  # noqa: E402


def deb_file_bytes(deb: Path, rel: str) -> bytes | None:
    """The bytes of the regular file `rel` in the data archive of a .deb, or None."""
    for name, blob in inv_mod._ar_members(Path(deb).read_bytes()):
        if name.startswith("data.tar"):
            with inv_mod._untar(name, blob) as t:
                for m in t.getmembers():
                    if m.name.removeprefix("./").lstrip("/") == rel and m.isfile():
                        return t.extractfile(m).read()
    return None


def doc_link_target(deb: dict) -> str | None:
    """The package whose documentation directory usr/share/doc/<package> links to in this .deb (read_deb's record), or None."""
    doc = f"usr/share/doc/{deb['package']}"
    f = deb["files"].get(doc)
    if not f or f["type"] != "symlink":
        return None
    dest = posixpath.normpath(posixpath.join("usr/share/doc", f["target"])) if not f["target"].startswith("/") else f["target"].lstrip("/")
    head, _, other = dest.rpartition("/")
    return other if head == "usr/share/doc" and other and other != deb["package"] else None


def apt_download(package: str, version: str, dest: Path) -> Path | None:
    """`apt-get download package=version` into dest; the .deb, or None."""
    dest.mkdir(parents=True, exist_ok=True)
    before = set(dest.glob("*.deb"))
    r = subprocess.run(["apt-get", "download", f"{package}={version}"], cwd=dest, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print(f"package_notices: apt-get download {package}={version} failed: {r.stderr.strip()[-300:]}", file=sys.stderr)
        return None
    new = sorted(set(dest.glob("*.deb")) - before)
    return new[0] if new else None


def notice_for(deb_path: Path, d: dict, staged: dict, notice_debs: Path, download=apt_download) -> tuple[bytes | None, str]:
    """(copyright bytes, where they come from) for one staged package."""
    own = d["files"].get(f"usr/share/doc/{d['package']}/copyright")
    if own and own["type"] == "file":
        return deb_file_bytes(deb_path, f"usr/share/doc/{d['package']}/copyright"), "own"
    other = doc_link_target(d)
    if not other:
        return None, "the .deb has no copyright file and no documentation link"
    same = (d["source"], d["source_version"])
    cand = staged.get(other)
    if cand is None:                          # a .deb already downloaded (a rebuild) counts only if it is of the same source and source version
        cand = next(((p, r) for p, r in ((p, inv_mod.read_deb(p)) for p in sorted(notice_debs.glob("*.deb")))
                     if r["package"] == other and (r["source"], r["source_version"]) == same), None)
    if cand is None:
        got = download(other, d["version"], notice_debs)
        cand = (got, inv_mod.read_deb(got)) if got else None
    if cand is None:
        return None, f"its documentation links to {other}, whose .deb could not be had"
    path, r = cand
    if (r["source"], r["source_version"]) != same:
        return None, f"its documentation links to {other}, built from {r['source']} {r['source_version']}, not {d['source']} {d['source_version']}"
    data = deb_file_bytes(path, f"usr/share/doc/{other}/copyright")
    return (data, f"of {other} {r['version']}") if data is not None else (None, f"{other}'s .deb has no copyright file")


def add_notices(root: Path, debs_dir: Path, notice_debs: Path, tools: dict, removed=(), download=apt_download) -> tuple[list[str], list[str]]:
    """Write the copies. Returns (lines describing what was written, packages left without a copy)."""
    rel_dir = tools["kinds"]["snap"].get("package_notice_dir")
    if not rel_dir:
        raise inv_mod.Refused("linux-bundle-tools.json names no package_notice_dir for the snap")
    debs = sorted(debs_dir.glob("*.deb"))
    if not debs:
        raise inv_mod.Refused(f"no staged .deb files in {debs_dir}")
    staged = {}
    for p in debs:
        r = inv_mod.read_deb(p)
        staged[r["package"]] = (p, r)
    written, missing = [], []
    for name in sorted(staged):
        if name in removed:
            continue
        path, d = staged[name]
        data, how = notice_for(path, d, staged, notice_debs, download)
        if data is None:
            missing.append(f"{name} {d['version']}: {how}")
            continue
        out = root / rel_dir / name / "copyright"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        os.chmod(out, 0o644)
        if how != "own":
            written.append(f"{name}: {how}")
    return written, missing


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snap")
    s.add_argument("--root", required=True, type=Path, help="the part install directory ($CRAFT_PART_INSTALL)")
    s.add_argument("--debs", required=True, type=Path, help="directory of the staged .deb files (parts/<part>/stage_packages)")
    s.add_argument("--notice-debs", required=True, type=Path, help="where a linked package's .deb is downloaded (parts/<part>/notice_debs)")
    s.add_argument("--removed-packages", type=Path, help="bundle_prune.py's list of the staged packages removed whole")
    s.add_argument("--tools", type=Path, default=inv_mod.TOOLS_FILE)
    a = ap.parse_args(argv)
    try:
        removed = set(a.removed_packages.read_text(encoding="utf-8").split()) if a.removed_packages else set()
        a.notice_debs.mkdir(parents=True, exist_ok=True)
        written, missing = add_notices(a.root, a.debs, a.notice_debs, inv_mod.load_tools(a.tools), removed)
    except Exception as e:                    # noqa: BLE001 - any failure stops the build (2); only missing notices are 3
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    for w in written:
        print(f"package_notices: {w}")
    for m in missing:
        print(f"package_notices: NO NOTICE: {m}")
    print(f"package_notices: {len(missing)} staged packages without a copy of their notice")
    return 3 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
