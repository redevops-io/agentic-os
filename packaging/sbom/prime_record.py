#!/usr/bin/env python3
"""Make the snap's staged-packages record say what the snap ships, after the gnome extension's gpu cleanup has run.
Standard library only.

  prime_record.py snap --prime PRIME_DIR --debs STAGED_DEBS_DIR --cleanup GPU_CLEANUP_SCRIPT --provider mesa-2404 --work SCRATCH_DIR

Why: snap/local/record-staged-packages.sh writes usr/share/doc/railsapps/staged-packages.tsv in the app part's override-build, and
package_notices.py writes a notice copy for each package in it. The gnome extension adds the part gnome/gpu/cleanup (core24 prefixes its GPU
parts with gnome/) with `after:` every part of
snapcraft.yaml, so no part can be ordered after it; its override-prime runs canonical/gpu-snap's bin/gpu-2404-cleanup, which deletes from the
snap every path the mesa-2404 content snap lists (the list is gpu-snap's lists/mesa-2404.<arch>.list, globs included) and then every dangling
link and empty directory. About 39 staged packages (libsensors5, libx11-6, the Mesa and Wayland libraries, libicu74, libxml2, ...) lose every
file to it, yet the record written before it still named them, with a notice copy each.

So the app part's override-prime runs this after `craftctl default`, when the app part's files are in the prime directory and the
gnome/gpu/cleanup part's source (parts/gnome/gpu/cleanup/src) (pulled before any part is built) is at hand. It runs THAT cleanup script itself, unchanged, on a hard-linked copy of the prime
directory (CRAFT_PRIME pointed at the copy; the real prime directory is not touched), and a staged package none of whose files is left in the
copy ships nothing: its row is taken out of the record and its notice copy out of the prime directory. The record's first line then says that
its rows are what ships (MARKER). The cleanup itself still runs later, as the extension's own part, on the real prime directory; the
inventory (linux_bundle_inventory.py) checks the built snap both ways: every package that ships files is a row, and every row ships files.
Any difference between this run of the script and the real one is refused there, not here. A package linux-bundle-tools.json lists as not to be
shipped in the snap (libjbig0) is never taken out here: its row stays, so the inventory's refusal of a not-shipped package in the record still fires.
Exit codes: 0 done (packages taken out listed); 2 refused (no record, no staged .deb, the cleanup script missing or failing, any error).
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import linux_bundle_inventory as inv_mod  # noqa: E402
from bundle_prune import _inside, deb_listing  # noqa: E402

#: the record's first line once its rows are reconciled with what the snap ships (linux_bundle_inventory.staged_record reads it)
MARKER = inv_mod.STAGED_RECORD_MARKER
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]+")          # Debian policy 5.6.1: a package name (it names a directory removed below)


def _link_or_copy(src: str, dst: str) -> None:
    try:
        os.link(src, dst, follow_symlinks=False)
    except OSError:
        shutil.copy2(src, dst, follow_symlinks=False)


def after_cleanup(prime: Path, cleanup: Path, provider: str, work: Path, env: dict | None = None) -> Path:
    """A copy of `prime` (files hard-linked, links copied as links) after `cleanup provider` has run on it with CRAFT_PRIME set to the copy."""
    if not cleanup.is_file():
        raise inv_mod.Refused(f"no gpu cleanup script at {cleanup} (the gnome extension's gnome/gpu/cleanup part source)")
    copy = work / "prime"
    run_env = dict(os.environ if env is None else env, CRAFT_PRIME=str(copy))
    if not run_env.get("CRAFT_TARGET_ARCH"):
        raise inv_mod.Refused("CRAFT_TARGET_ARCH is not set: the cleanup script picks its list by it")
    if work.exists():
        shutil.rmtree(work)
    shutil.copytree(prime, copy, symlinks=True, copy_function=_link_or_copy)
    subprocess.run(["bash", str(cleanup), provider], env=run_env, check=True, text=True, encoding="utf-8", errors="replace")
    return copy


def shipped_after(copy: Path, debs: list[Path]) -> dict[str, bool]:
    """package -> whether any of the files its staged .deb holds is left in `copy` (directories aside; a path under a link is not followed)."""
    out: dict[str, bool] = {}
    for deb in debs:
        package, files = deb_listing(deb)
        left = False
        for rel in files:
            p = _inside(copy, rel)
            if p is not None and os.path.lexists(p):
                left = True
                break
        out[package] = out.get(package, False) or left
    return out


def reconcile(prime: Path, debs_dir: Path, cleanup: Path, provider: str, work: Path, tools: dict, env: dict | None = None) -> list[str]:
    """Rewrite the prime directory's record without the packages the cleanup leaves no file of, and remove their notice copies. Returns them."""
    spec = tools["kinds"]["snap"]
    rel = spec.get("staged_record")
    notice_dir = spec.get("package_notice_dir")
    if not rel:
        raise inv_mod.Refused("linux-bundle-tools.json names no snap staged_record")
    record = inv_mod.staged_record(prime, tools)
    if record is None or record["malformed"] or record.get("reconciled"):
        raise inv_mod.Refused(f"{rel} in the prime directory is missing, not the staged-packages table, or already reconciled")
    bad = sorted(r["package"] for r in record["rows"] if not _PACKAGE.fullmatch(r["package"]))
    if bad:
        raise inv_mod.Refused(f"not a Debian package name in the record: {', '.join(bad)}")
    debs = sorted(debs_dir.glob("*.deb"))
    if not debs:
        raise inv_mod.Refused(f"no staged .deb files in {debs_dir}")
    try:
        ships = shipped_after(after_cleanup(prime, cleanup, provider, work, env), debs)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    missing = sorted(r["package"] for r in record["rows"] if r["package"] not in ships)
    if missing:
        raise inv_mod.Refused(f"in the record but not a staged .deb: {', '.join(missing)}")
    denied = {d["package"] for d in tools.get("not_shipped", []) if "snap" in d.get("kinds", inv_mod.KINDS)}
    gone = sorted(r["package"] for r in record["rows"] if not ships[r["package"]] and r["package"] not in denied)
    kept = [r for r in record["rows"] if r["package"] not in gone]
    head = ["package", "version", "architecture", "source", "source_version"]
    lines = [MARKER, "\t".join(head)] + ["\t".join(r[k] for k in head) for r in kept]
    out = prime / rel
    out.unlink()                       # prime files can be hard links of the stage and install directories: replace, never edit in place
    out.write_text("".join(f"{ln}\n" for ln in lines), encoding="utf-8")
    out.chmod(0o644)
    for package in gone:
        d = _inside(prime, f"{notice_dir}/{package}") if notice_dir else None
        if d is not None and d.is_dir() and not d.is_symlink():
            shutil.rmtree(d)
    return gone


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snap")
    s.add_argument("--prime", required=True, type=Path, help="the prime directory ($CRAFT_PRIME), after the app part's own prime")
    s.add_argument("--debs", required=True, type=Path, help="directory of the staged .deb files (parts/<part>/stage_packages)")
    s.add_argument("--cleanup", required=True, type=Path, help="the gnome extension's cleanup script (parts/gnome/gpu/cleanup/src/bin/gpu-2404-cleanup)")
    s.add_argument("--provider", required=True, help="the content snap the extension cleans up for (mesa-2404 on core24)")
    s.add_argument("--work", required=True, type=Path, help="a scratch directory on the prime directory's file system (removed afterwards)")
    s.add_argument("--tools", type=Path, default=inv_mod.TOOLS_FILE)
    a = ap.parse_args(argv)
    try:
        gone = reconcile(a.prime, a.debs, a.cleanup, a.provider, a.work, inv_mod.load_tools(a.tools))
    except (inv_mod.Refused, OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(f"prime_record: staged packages the gpu cleanup leaves no file of, taken out of the record: {', '.join(gone) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
