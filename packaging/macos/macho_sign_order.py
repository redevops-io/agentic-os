#!/usr/bin/env python3
"""List the Mach-O files of a macOS .app in inside-out signing order (Mac App Store flavour, onedir sidecar).

  python3 -I packaging/macos/macho_sign_order.py <App.app> [--json]

Inside-out: every nested file is signed before the code that contains or loads it, and the bundle itself last, so no
`codesign --deep` is needed. Three roles, each signed differently:

  library     a dylib or Python extension module (Contents/Frameworks/...): signed with NO entitlements
  executable  a nested executable (Contents/MacOS/redevops-sidecar, a helper): signed with the nested-code entitlements
              (app-sandbox + inherit, and nothing else)
  helper      Contents/MacOS/rails-mcp, the MCP helper another application starts: signed with its OWN sandbox entitlements
              (app-sandbox + network.client, no inherit: it has no sandboxed parent)
  main        the bundle's CFBundleExecutable: signed last, as part of the bundle, with the app entitlements

Files are recognised by their Mach-O magic (thin 32/64-bit or universal), never by name; symbolic links are skipped (codesign
seals a link as a link). Standard library only.
"""
from __future__ import annotations

import argparse
import json
import plistlib
import sys
from pathlib import Path

MAGICS = {
    b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe",  # thin 64 / 32-bit, little-endian
    b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce",  # thin, big-endian
    b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf",  # universal (fat / fat64)
}
MH_EXECUTE = 2
#: nested executables that other applications start (so they cannot inherit this app's sandbox): role "helper", by name
HELPERS = ("rails-mcp",)


def is_macho(p: Path) -> bool:
    try:
        with p.open("rb") as f:
            head = f.read(4)
    except OSError:
        return False
    if head == b"\xca\xfe\xba\xbe":
        # Java class files share this magic; a universal binary has a small architecture count next
        with p.open("rb") as f:
            f.seek(4)
            n = int.from_bytes(f.read(4), "big")
        return 0 < n < 32
    return head in MAGICS


def filetype(p: Path) -> int | None:
    """MH_* file type of a thin little-endian Mach-O (the only kind PyInstaller produces on arm64/x86_64); None otherwise."""
    with p.open("rb") as f:
        head = f.read(16)
    if head[:4] in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
        return int.from_bytes(head[12:16], "little")
    return None


def sign_order(app: Path) -> list[dict]:
    contents = app / "Contents"
    info = contents / "Info.plist"
    main_name = plistlib.loads(info.read_bytes()).get("CFBundleExecutable") if info.is_file() else None
    main = (contents / "MacOS" / main_name) if main_name else None
    found = []
    for p in sorted(contents.rglob("*")):
        if p.is_symlink() or not p.is_file() or not is_macho(p):
            continue
        rel = p.relative_to(app).as_posix()
        if main is not None and p == main:
            role = "main"
        elif p.parent == contents / "MacOS" and p.name in HELPERS:
            role = "helper"
        elif filetype(p) == MH_EXECUTE or p.parent == contents / "MacOS" or "/Helpers/" in f"/{rel}":
            role = "executable"
        else:
            role = "library"
        found.append({"path": rel, "role": role, "depth": len(Path(rel).parts)})
    rank = {"library": 0, "executable": 1, "helper": 1, "main": 2}
    # libraries first (deepest first), then nested executables and helpers, then the main executable
    found.sort(key=lambda e: (rank[e["role"]], -e["depth"], e["path"]))
    return [{"path": e["path"], "role": e["role"]} for e in found]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("app")
    ap.add_argument("--json", action="store_true", help="print JSON instead of '<role> <path>' lines")
    a = ap.parse_args()
    app = Path(a.app)
    if not (app / "Contents").is_dir():
        print(f"not an .app bundle: {app}", file=sys.stderr)
        return 2
    order = sign_order(app)
    if a.json:
        print(json.dumps(order, indent=1))
    else:
        for e in order:
            print(f"{e['role']:<10} {e['path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
