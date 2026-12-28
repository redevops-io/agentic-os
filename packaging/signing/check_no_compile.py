#!/usr/bin/env python3
"""A bundling log in which cargo compiled, downloaded or resolved anything is not a bundling-only run.

    check_no_compile.py LOG [LOG...]

`cargo tauri bundle` of the repackage job takes the build tree of the prebuild and only packages it. Any 'Compiling', 'Running `rustc`', 'Downloaded <crate> v<version>' or
'Updating crates.io index' line (colours stripped) means application code was built or fetched again, and the run fails. (The bundler's own download of the WebView2 installer is
not a cargo line and is checked by hash, windows_container_check.py.)"""
import re
import sys

ANSI = re.compile(r"\x1b\[[0-9;]*m")
FORBIDDEN = re.compile(r"^\s*(Compiling\s+\S+|Running\s+`.*rustc|Downloaded\s+\S+\s+v\d|Downloading\s+crates|Updating\s+(crates\.io|git)\b)")


def findings(text: str) -> list:
    return [line.strip() for line in ANSI.sub("", text).splitlines() if FORBIDDEN.match(line)]


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print("usage: check_no_compile.py LOG...", file=sys.stderr)
        return 2
    bad = []
    for path in argv:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if not text.strip():
            bad.append(f"{path}: the log is empty, so nothing was checked")
        bad += [f"{path}: {x}" for x in findings(text)]
    for b in bad:
        print("NO-COMPILE: " + b, file=sys.stderr)
    print("the bundling logs hold no compile, download or index line" if not bad else "")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
