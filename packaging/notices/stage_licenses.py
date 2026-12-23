#!/usr/bin/env python3
"""Stage the Licenses folder that every artifact carries.

Reads the four product licence files from the repository root and the generated third-party files
(THIRD_PARTY_NOTICES.txt, NOTICES_MISSING.md/.json from generate_notices.py, SOURCE-OFFER.md from
packaging/sbom/generate_source_offer.py, about.json from generate_about.py) and writes them, plus a
sha256 manifest, into --dest (default: deploy/launcher/src-tauri/licenses, which tauri.conf.json bundles as
Licenses/). Fails if anything is missing: an artifact without its licence files must not build.
Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRODUCT_FILES = ("LICENSE", "LICENSE-COMMONS-CLAUSE", "LICENSE.md", "LICENSING.md")
GENERATED_FILES = ("THIRD_PARTY_NOTICES.txt", "NOTICES_MISSING.md", "NOTICES_MISSING.json", "SOURCE-OFFER.md",
                   "about.json")   # about.json: generate_about.py (copied when present)
SOURCE_OFFER = "SOURCE-OFFER.md"
MANIFEST = "LICENSES-MANIFEST.json"
REQUIRED = PRODUCT_FILES + ("THIRD_PARTY_NOTICES.txt", "NOTICES_MISSING.md", SOURCE_OFFER)


def stage(notices_dir: Path, dest: Path, root: Path = ROOT, require_source_offer: bool = True) -> list[str]:
    """`require_source_offer` is False only for the lock-derived dry run of build-licenses.sh (--interim-lock), which is not a build."""
    errors = []
    for name in PRODUCT_FILES:
        if not (root / name).is_file():
            errors.append(f"missing product licence file {root / name}")
    for name in REQUIRED[len(PRODUCT_FILES):]:
        if name == SOURCE_OFFER and not require_source_offer:
            continue
        if not (notices_dir / name).is_file():
            errors.append(f"missing generated file {notices_dir / name} (run "
                          + ("packaging/sbom/generate_source_offer.py" if name == SOURCE_OFFER else "generate_notices.py") + ")")
    if errors:
        return errors
    dest.mkdir(parents=True, exist_ok=True)
    for old in dest.iterdir():              # the folder is generated: no stale files may survive
        if old.is_file():
            old.unlink()
    for name in PRODUCT_FILES:
        shutil.copyfile(root / name, dest / name)
    for name in GENERATED_FILES:
        if (notices_dir / name).is_file():
            shutil.copyfile(notices_dir / name, dest / name)
    files = {p.name: {"sha256": hashlib.sha256(p.read_bytes()).hexdigest(), "bytes": p.stat().st_size}
             for p in sorted(dest.iterdir()) if p.is_file() and p.name != MANIFEST}
    (dest / MANIFEST).write_text(json.dumps({"schema": 1, "files": files}, indent=2, sort_keys=True) + "\n",
                                 encoding="utf-8")
    return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--notices-dir", required=True, type=Path, help="output directory of generate_notices.py")
    ap.add_argument("--dest", type=Path, default=ROOT / "deploy" / "launcher" / "src-tauri" / "licenses")
    ap.add_argument("--no-source-offer", action="store_true", help="dry run from a lock-derived SBOM only: stage without SOURCE-OFFER.md")
    a = ap.parse_args(argv)
    errs = stage(a.notices_dir, a.dest, require_source_offer=not a.no_source_offer)
    for e in errs:
        print("ERROR:", e, file=sys.stderr)
    if not errs:
        print(f"staged {len(list(a.dest.iterdir()))} files -> {a.dest}")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
