#!/usr/bin/env python3
"""Index an audit's evidence folder and check it carries no secret, before the auditor cites it in a report.

    evidence_index.py DIR [--secret-file F ...] [--out DIR/SHA256SUMS]

Writes SHA256SUMS (sha256sum format, paths relative to DIR) so a report can cite each screenshot, tree dump or log by sha256 without committing it,
and refuses (exit 1) when a text file holds the content of a --secret-file (a dummy model key, an agent token file) or a one-time launch code
(`#lc=...` / `#tx=...` not redacted). Images are listed but not read for text: look at them before citing them. Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

LAUNCH = re.compile(r"#(lc|tx)=(?!<redacted>)[A-Za-z0-9_-]{8,}")
TEXT = {".txt", ".json", ".log", ".md", ".csv", ".xml", ".html", ".yml", ".yaml", ".ps1", ".py", ".sh", ".js"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("dir")
    ap.add_argument("--secret-file", action="append", default=[])
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    root = Path(a.dir)
    secrets = [s for s in (Path(f).read_text(encoding="utf-8", errors="replace").strip() for f in a.secret_file) if len(s) >= 8]
    out = Path(a.out) if a.out else root / "SHA256SUMS"
    lines, leaks = [], []
    for f in sorted(p for p in root.rglob("*") if p.is_file() and p != out):
        data = f.read_bytes()
        rel = f.relative_to(root).as_posix()
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
        if f.suffix.lower() in TEXT:
            text = data.decode("utf-8", errors="replace")
            if any(s in text for s in secrets):
                leaks.append(f"{rel}: holds the content of a --secret-file")
            if LAUNCH.search(text):
                leaks.append(f"{rel}: holds a one-time launch code")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")  # LF on Windows too: sha256sum -c reads a CR as part of the name
    print(f"{len(lines)} files indexed in {out}")
    for leak in leaks:
        print(f"LEAK: {leak}", file=sys.stderr)
    return 1 if leaks else 0


if __name__ == "__main__":
    sys.exit(main())
