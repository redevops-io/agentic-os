#!/usr/bin/env python3
"""Take out of a Linux bundle (the AppImage's AppDir, the snap's part install directory) what packaging/source-offer/linux-bundle-tools.json
'remove' names for that kind: the gdk-pixbuf TIFF loader, then each library of 'then_unused' (libtiff, libjbig (GPL-2.0-or-later), libLerc,
libdeflate) only once no remaining ELF file of the bundle needs it (DT_NEEDED). A library still needed stays: the inventory check then refuses its
package if linux-bundle-tools.json lists it as not shipped. Standard library only.

  bundle_prune.py snap --root PART_INSTALL_DIR --debs STAGED_DEBS_DIR --removed-packages OUT.txt

The AppImage: packaging/sbom/finalize_appimage.py calls remove_unneeded on the unpacked AppDir. The snap: snap/snapcraft.yaml's override-build runs
the `snap` command on $CRAFT_PART_INSTALL after the staged packages are unpacked into it and the application payload is in place, before
snap/local/record-staged-packages.sh writes the staged-packages record. A staged package none of whose files (apart from its own
usr/share/doc/<package>/) is left is removed whole, its documentation included, and named in OUT.txt, so the record does not list it as shipped
and its source and notice are not required. Exit codes: 0 done; 2 refused (an ELF file whose dependencies cannot be read, a bad spec or input).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import linux_bundle_inventory as inv_mod  # noqa: E402


def _drop_loader_from_cache(cache: Path, loader: str) -> bool:
    """Remove the block of `loader` from a gdk-pixbuf loaders.cache (blocks are separated by blank lines; the first line names the module)."""
    text = cache.read_text(encoding="utf-8")
    blocks = text.split("\n\n")

    def module(block: str) -> str:
        first = next((ln for ln in block.strip().splitlines() if ln.strip() and not ln.lstrip().startswith("#")), "")
        return first.strip().strip('"').rsplit("/", 1)[-1]
    kept = [b for b in blocks if module(b) != loader]
    if len(kept) == len(blocks):
        return False
    cache.write_text("\n\n".join(kept), encoding="utf-8")
    return True


def _entries(root: Path):
    """Every regular file and symbolic link under root; symbolic links to directories are not followed."""
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            p = Path(dp) / n
            if p.is_symlink() or (n in fns and p.is_file()):
                yield p


def _is_elf(p: Path) -> bool:
    with open(p, "rb") as f:
        return f.read(4) == b"\x7fELF"


def _link_dest(root: Path, p: Path) -> str:
    target = os.readlink(p)
    return os.path.normpath(os.path.join(p.parent, target)) if not os.path.isabs(target) else os.path.normpath(root / target.lstrip("/"))


def remove_unneeded(root: Path, tools: dict, kind: str = "appimage") -> list[str]:
    """The 'remove' entry of linux-bundle-tools.json for `kind`: delete the named gdk-pixbuf loaders (and their entries in any loaders.cache), then
    each library of 'then_unused' that no remaining ELF file under root needs (DT_NEEDED), until nothing more can go. A library is the file of that
    name or any ELF file whose SONAME it is (a snap stages libtiff.so.6.0.1 behind the libtiff.so.6 link), with the links that pointed at it.
    Returns the removed paths, relative to root."""
    spec = (tools["kinds"][kind].get("remove") or {})
    removed: list[str] = []
    needs: dict[str, list[str]] = {}                                     # every ELF file's DT_NEEDED, read once
    sonames: dict[str, str | None] = {}
    for p in _entries(root):
        if p.is_symlink() or not _is_elf(p):
            continue
        info = inv_mod.elf_info(p.read_bytes())
        if not info:                                                     # fail closed: what it needs is unknown, so nothing is removed
            raise inv_mod.Refused(f"{p.relative_to(root).as_posix()}: an ELF file whose dependencies cannot be read")
        needs[os.path.normpath(p)], sonames[os.path.normpath(p)] = info["needed"], info["soname"]

    def delete(name: str, by_soname: bool):
        gone = set()
        for p in sorted(_entries(root)):
            key = os.path.normpath(p)
            if p.name == name or (by_soname and not p.is_symlink() and sonames.get(key) == name):
                removed.append(p.relative_to(root).as_posix())
                gone.add(key)
                needs.pop(key, None)
                p.unlink()
        while gone:                                                      # only links that pointed at what was just removed (and links to those)
            more = set()
            for p in sorted(_entries(root)):
                if p.is_symlink() and _link_dest(root, p) in gone:
                    removed.append(p.relative_to(root).as_posix())
                    more.add(os.path.normpath(p))
                    p.unlink()
            gone = more

    for loader in spec.get("loaders", []):
        delete(loader, by_soname=False)
        for cache in sorted(p for p in _entries(root) if p.name == "loaders.cache" and not p.is_symlink()):
            if _drop_loader_from_cache(cache, loader):
                removed.append(f"{cache.relative_to(root).as_posix()} (entry {loader})")
    pending = list(spec.get("then_unused", []))
    while True:
        needed = {n for ns in needs.values() for n in ns}
        gone = [s for s in pending if s not in needed]
        if not gone:
            break
        for s in gone:
            delete(s, by_soname=True)
            pending.remove(s)
    return removed


def _inside(root: Path, rel: str) -> Path | None:
    """root/rel when rel is a plain relative path whose parent directories are real directories inside root (no link is followed), else None."""
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return None
    p = root / rel
    parent = p.parent
    while parent != root:
        if parent.is_symlink():
            return None
        parent = parent.parent
    return p


def deb_listing(path: Path) -> tuple[str, list[str]]:
    """(package, every path its data archive holds apart from directories) of one .deb, without reading the files' contents into hashes."""
    package, paths = None, []
    for name, blob in inv_mod._ar_members(Path(path).read_bytes()):
        if name.startswith("control.tar"):
            with inv_mod._untar(name, blob) as t:
                for m in t.getmembers():
                    if m.name.removeprefix("./") == "control":
                        package = inv_mod.parse_control(t.extractfile(m).read().decode("utf-8", "replace")).get("Package")
        elif name.startswith("data.tar"):
            with inv_mod._untar(name, blob) as t:
                paths = [m.name.removeprefix("./").lstrip("/") for m in t.getmembers() if not m.isdir()]
    if not package:
        raise inv_mod.Refused(f"{Path(path).name}: no package name in its control file")
    return package, [p for p in paths if p]


def drop_emptied_packages(root: Path, debs: list[Path], removed: list[str]) -> tuple[list[str], list[str]]:
    """A staged package that lost files to remove_unneeded and has none of its other files left (its own usr/share/doc/<package>/ aside) is gone:
    delete what is left of it there (its changelog, copyright and NOTICE) and name it. Returns (removed packages, removed paths)."""
    gone_paths = set(removed)
    packages, paths = [], []
    for deb in sorted(debs):
        package, files = deb_listing(deb)
        doc = f"usr/share/doc/{package}"
        payload = [rel for rel in files if rel != doc and not rel.startswith(doc + "/")]
        if not payload or not gone_paths.intersection(payload):
            continue
        if any(os.path.lexists(root / rel) for rel in payload):
            continue
        for rel in sorted(rel for rel in files if rel == doc or rel.startswith(doc + "/")):
            p = _inside(root, rel)
            if p is not None and (p.is_symlink() or p.is_file()):
                p.unlink()
                paths.append(rel)
        for rel in sorted({str(Path(rel).parent) for rel in files if rel.startswith(doc + "/")}, key=len, reverse=True):
            p = _inside(root, rel)
            if p is not None and p.is_dir() and not p.is_symlink() and not any(p.iterdir()):
                p.rmdir()
        packages.append(package)
    return sorted(set(packages)), paths


def prune_snap(root: Path, debs_dir: Path, tools: dict) -> tuple[list[str], list[str]]:
    debs = sorted(debs_dir.glob("*.deb"))
    if not debs:
        raise inv_mod.Refused(f"no staged .deb files in {debs_dir}")
    removed = remove_unneeded(root, tools, "snap")
    packages, docs = drop_emptied_packages(root, debs, removed)
    # the build itself refuses a snap that would still carry a package not to be shipped (not only the inventory step after it)
    denied = {d["package"] for d in tools.get("not_shipped", []) if "snap" in d.get("kinds", inv_mod.KINDS)}
    left = sorted(pkg for pkg in (deb_listing(d)[0] for d in debs) if pkg in denied and pkg not in packages)
    if left:
        raise inv_mod.Refused(f"staged but not removed whole, and not to be shipped in the snap: {', '.join(left)} "
                              "(another file still needs its library, or it ships more than its library and its docs)")
    return packages, removed + docs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snap")
    s.add_argument("--root", required=True, type=Path, help="the part install directory ($CRAFT_PART_INSTALL)")
    s.add_argument("--debs", required=True, type=Path, help="directory of the staged .deb files (parts/<part>/stage_packages)")
    s.add_argument("--removed-packages", required=True, type=Path, help="written: the staged packages removed whole, one per line")
    s.add_argument("--tools", type=Path, default=inv_mod.TOOLS_FILE)
    a = ap.parse_args(argv)
    try:
        packages, paths = prune_snap(a.root, a.debs, inv_mod.load_tools(a.tools))
    except (inv_mod.Refused, OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    a.removed_packages.parent.mkdir(parents=True, exist_ok=True)
    a.removed_packages.write_text("".join(f"{p}\n" for p in packages), encoding="utf-8")
    print(f"bundle_prune: removed {len(paths)} paths: {', '.join(paths) or 'none'}")
    print(f"bundle_prune: staged packages removed whole: {', '.join(packages) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
