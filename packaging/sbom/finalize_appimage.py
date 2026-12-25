#!/usr/bin/env python3
"""Finish the AppImage the Tauri bundler made, on the machine that built it: put the licence notice of every Ubuntu package it bundles inside it,
and write its operating-system inventory from the finished file. Standard library only (plus squashfs-tools).

  finalize_appimage.py --appimage FILE --arch amd64|arm64 --first-party-deb APP.deb --inventory OUT.json [--dpkg-root /]

packaging/build-launcher.sh runs it on Linux right after `cargo tauri build`, before build-manifest.json records the bundle hashes, so every later
step (the SBOM, the manifest, the qualification) sees the finished AppImage. Steps:

  1. unpack the squashfs behind the AppImage runtime, and remove what linux-bundle-tools.json 'remove' names (the gdk-pixbuf TIFF loader, and the
     libraries only it needed: libtiff, libjbig (GPL-2.0-or-later), libLerc, libdeflate), each library only once no remaining ELF file needs it;
  2. add the licence texts: /usr/share/common-licenses of this machine (the full texts the packages' copyright files refer to) and the texts of the
     AppImage tool parts (packaging/source-offer/linux-bundle-tools.json, checked by sha256) under usr/share/doc/appimage-tools/;
  3. attribute every file to its package with the package database of this machine (linux_bundle_inventory.py), and copy each package's own
     /usr/share/doc/<package>/copyright into the AppImage; repeat until every package attributed has its notice;
  4. pack the squashfs again (zstd, root-owned, fixed timestamps) behind the SAME runtime bytes and replace the AppImage. Only the runtime's
     .digest_md5 section (appimagetool's MD5 of the original image, which the repacked image no longer has) is zeroed: no digest;
  5. unpack the finished AppImage and write its inventory (linux_bundle_inventory.py scan); exit 1 if the inventory has a problem
     (an unattributed file, a package without version, source or notice), so a bundle that cannot be accounted for fails its build.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import linux_bundle_inventory as inv_mod  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _copy_text(src: Path, dest: Path) -> bool:
    if dest.exists():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    os.chmod(dest, 0o644)
    return True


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


def remove_unneeded(appdir: Path, tools: dict) -> list[str]:
    """The 'remove' entry of linux-bundle-tools.json: delete the named gdk-pixbuf loaders (and their entries in loaders.cache), then each library of
    'then_unused' that no remaining ELF file of the AppImage needs (DT_NEEDED), until nothing more can go. A library still needed stays: the
    inventory check then refuses it if the package is listed as not shipped. Returns the removed paths."""
    spec = (tools["kinds"]["appimage"].get("remove") or {})
    removed = []

    def delete(name: str):
        gone = set()
        for p in sorted(appdir.rglob(name)):
            if p.is_symlink() or p.is_file():
                removed.append(p.relative_to(appdir).as_posix())
                gone.add(os.path.normpath(p))
                p.unlink()
        for p in sorted(appdir.rglob("*")):                             # only links that pointed at what was just removed
            if p.is_symlink():
                target = os.readlink(p)
                dest = os.path.normpath(os.path.join(p.parent, target)) if not os.path.isabs(target) else os.path.normpath(appdir / target.lstrip("/"))
                if dest in gone:
                    removed.append(p.relative_to(appdir).as_posix())
                    p.unlink()

    for loader in spec.get("loaders", []):
        delete(loader)
        for cache in sorted(appdir.rglob("loaders.cache")):
            if _drop_loader_from_cache(cache, loader):
                removed.append(f"{cache.relative_to(appdir).as_posix()} (entry {loader})")
    pending = list(spec.get("then_unused", []))
    while True:
        needed = set()
        for p in appdir.rglob("*"):
            if p.is_file() and not p.is_symlink():
                with open(p, "rb") as f:
                    if f.read(4) != b"\x7fELF":
                        continue
                info = inv_mod.elf_info(p.read_bytes())
                if not info:                                        # fail closed: what it needs is unknown, so nothing is removed
                    raise inv_mod.Refused(f"{p.relative_to(appdir).as_posix()}: an ELF file whose dependencies cannot be read")
                needed |= set(info["needed"])
        gone = [s for s in pending if s not in needed]
        if not gone:
            break
        for s in gone:
            delete(s)
            pending.remove(s)
    return removed


def add_tool_texts(appdir: Path, tools: dict) -> int:
    spec = tools["kinds"]["appimage"]
    texts_dir = ROOT / tools["texts_dir"]
    n = 0
    wanted = [(t["text"], t["text_sha256"]) for t in spec.get("tools", [])] + [(t["text"], t["text_sha256"]) for t in (spec.get("runtime") or {}).get("texts", [])]
    for name, sha in wanted:
        src = texts_dir / name
        if hashlib.sha256(src.read_bytes()).hexdigest() != sha:
            raise inv_mod.Refused(f"{src.relative_to(ROOT)} is not the text linux-bundle-tools.json names (sha256)")
        n += _copy_text(src, appdir / spec["notice_dir"] / name)
    return n


def add_common_licenses(appdir: Path, dpkg_root: Path) -> int:
    src = dpkg_root / "usr" / "share" / "common-licenses"
    n = 0
    if src.is_dir():
        for p in sorted(src.iterdir()):
            real = Path(os.path.realpath(p))
            if real.is_file():
                n += _copy_text(real, appdir / "usr" / "share" / "common-licenses" / p.name)
    return n


def add_package_notices(appdir: Path, idx: inv_mod.Index, arch: str, first_party: tuple, tools: dict, dpkg_root: Path) -> list[str]:
    """Copy each attributed package's copyright file in, until no attributed package is without one. Returns the packages still without."""
    for _ in range(4):
        body = inv_mod.classify(inv_mod.walk(appdir), "appimage", arch, first_party, idx, tools, appdir)
        added = 0
        for p in body["packages"]:
            if p.get("notice"):
                continue
            src = dpkg_root / "usr" / "share" / "doc" / p["package"] / "copyright"
            real = Path(os.path.realpath(src))
            if real.is_file():
                added += _copy_text(real, appdir / "usr" / "share" / "doc" / p["package"] / "copyright")
        if not added:
            return [p["package"] for p in body["packages"] if not p.get("notice")]
    return [p["package"] for p in body["packages"] if not p.get("notice")]


def digest_section(runtime: bytes):
    """(offset, size) of the runtime's .digest_md5 section, or None."""
    E = "<" if runtime[5] == 1 else ">"
    shoff, = struct.unpack_from(E + "Q", runtime, 0x28)
    shentsize, shnum, shstrndx = struct.unpack_from(E + "HHH", runtime, 0x3A)
    secs = [struct.unpack_from(E + "IIQQQQ", runtime, shoff + i * shentsize) for i in range(shnum)]
    if not secs or shstrndx >= len(secs):
        return None
    stroff = secs[shstrndx][4]
    for name, _t, _f, _a, off, size in secs:
        end = runtime.find(b"\0", stroff + name)
        if runtime[stroff + name:end] == b".digest_md5":
            return off, size
    return None


def runtime_without_digest(runtime: bytes) -> bytes:
    """The runtime bytes with the .digest_md5 section zeroed: appimagetool's MD5 of the original image, which a repacked image no longer has.
    A zero digest says "no digest"; the runtime itself never reads it."""
    sec = digest_section(runtime)
    if sec is None:
        return runtime
    off, size = sec
    return runtime[:off] + b"\0" * size + runtime[off + size:]


def repack(appimage: Path, runtime_size: int, appdir: Path, work: Path) -> None:
    exe = shutil.which("mksquashfs")
    if not exe:
        raise inv_mod.Refused("mksquashfs (squashfs-tools) is needed to pack the AppImage again")
    sqfs = work / "new.squashfs"
    r = subprocess.run([exe, str(appdir), str(sqfs), "-comp", "zstd", "-b", "131072", "-root-owned", "-noappend", "-no-xattrs",
                        "-mkfs-time", "0", "-all-time", "0", "-no-progress", "-quiet"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise inv_mod.Refused(f"mksquashfs failed ({r.returncode}): {r.stderr.strip()[-400:]}")
    out = work / appimage.name
    with open(appimage, "rb") as src, open(out, "wb") as dst:
        dst.write(runtime_without_digest(src.read(runtime_size)))
        with open(sqfs, "rb") as s:
            shutil.copyfileobj(s, dst, 1 << 20)
    os.chmod(out, 0o755)
    shutil.move(str(out), str(appimage))


def finalize(appimage: Path, arch: str, deb: Path, inventory: Path, dpkg_root: Path = Path("/"), tools_path: Path = inv_mod.TOOLS_FILE) -> list[str]:
    tools = inv_mod.load_tools(tools_path)
    rt = inv_mod.runtime_facts(appimage)
    with open(appimage, "rb") as f:
        original_runtime = f.read(rt["offset"])
    first_party = inv_mod.first_party_index(deb)
    idx = inv_mod.host_index(dpkg_root)
    work = Path(tempfile.mkdtemp(prefix="appimage-finalize-"))          # not in the bundle directory, whose files build_manifest.py hashes
    try:
        appdir = work / "root"
        inv_mod.unsquash(appimage, rt["offset"], appdir)
        gone = remove_unneeded(appdir, tools)
        print(f"finalize: removed {len(gone)} paths: {', '.join(gone) or 'none'}")
        n_tools = add_tool_texts(appdir, tools)
        n_common = add_common_licenses(appdir, dpkg_root)
        left = add_package_notices(appdir, idx, arch, first_party, tools, dpkg_root)
        print(f"finalize: added {n_tools} tool licence texts, {n_common} common licence texts; packages without a copyright file: {left or 'none'}")
        repack(appimage, rt["offset"], appdir, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    with open(appimage, "rb") as f:
        now = f.read(rt["offset"])
    if inv_mod.runtime_facts(appimage)["offset"] != rt["offset"] or now != runtime_without_digest(original_runtime):
        raise inv_mod.Refused("the repacked AppImage does not carry the same runtime bytes (apart from the zeroed .digest_md5)")
    doc = inv_mod.scan(appimage, "appimage", arch, deb, idx, None, tools)
    inventory.parent.mkdir(parents=True, exist_ok=True)
    inventory.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    probs = inv_mod.problems(doc, tools)
    print(f"finalize: {appimage.name}: {len(doc['packages'])} packages from {len(doc['sources'])} source packages -> {inventory}")
    return probs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--appimage", required=True, type=Path)
    ap.add_argument("--arch", required=True, choices=sorted(inv_mod.ARCHES))
    ap.add_argument("--first-party-deb", required=True, type=Path)
    ap.add_argument("--inventory", required=True, type=Path)
    ap.add_argument("--dpkg-root", type=Path, default=Path("/"))
    ap.add_argument("--tools", type=Path, default=inv_mod.TOOLS_FILE)
    a = ap.parse_args(argv)
    try:
        probs = finalize(a.appimage, a.arch, a.first_party_deb, a.inventory, a.dpkg_root, a.tools)
    except (inv_mod.Refused, OSError, ValueError, KeyError, struct.error, subprocess.CalledProcessError) as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    for p in probs:
        print(f"PROBLEM: {p}")
    return 1 if probs else 0


if __name__ == "__main__":
    sys.exit(main())
