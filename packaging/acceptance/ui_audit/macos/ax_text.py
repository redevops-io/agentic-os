#!/usr/bin/env python3
"""Print a gui.js `ax` dump as what a person reads: the visible text and controls of each window, with the centre of each control (for a click),
then the indented tree (role | subrole | name | value @pos size). Standard library only.

    ax_text.py DUMP.json [--tree-only | --text-only]
"""
from __future__ import annotations

import json
import sys

CONTROLS = ("AXButton", "AXLink", "AXTextField", "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXHeading", "AXTextArea", "AXComboBox", "AXMenuItem")


def centre(n):
    p, z = n.get("pos"), n.get("size")
    return f"{int(p[0] + z[0] / 2)},{int(p[1] + z[1] / 2)}" if p and z else "?"


def text_lines(n, out):
    role = n.get("role")
    label = n.get("name") or n.get("desc") or n.get("title") or ""
    if role == "AXStaticText" and (n.get("value") or label):
        out.append(str(n.get("value") or label))
    elif role in CONTROLS:
        val = n.get("value") if role in ("AXTextField", "AXTextArea", "AXCheckBox", "AXComboBox", "AXRadioButton") else ""
        if role == "AXTextField" and n.get("subrole") == "AXSecureTextField":
            val = "<secure field>" if val else ""
        out.append(f"[{role[2:]}: {label}{(' = ' + str(val)) if val not in (None, '') else ''}{'' if n.get('enabled', True) else ' (disabled)'}] @{centre(n)}")
    for k in n.get("kids", []):
        text_lines(k, out)


def tree_lines(n, out, depth=0):
    label = " | ".join(str(n.get(k)) for k in ("role", "subrole", "name", "value") if n.get(k) not in (None, ""))
    out.append("  " * depth + label + ("" if n.get("enabled", True) else "  [DISABLED]") + f"  @{n.get('pos')} {n.get('size')}")
    for k in n.get("kids", []):
        tree_lines(k, out, depth + 1)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    windows = json.load(open(argv[0], encoding="utf-8"))
    mode = argv[1] if len(argv) > 1 else ""
    for i, w in enumerate(windows):
        if mode != "--tree-only":
            lines = []
            text_lines(w, lines)
            print(f"== window {i}: {w.get('name') or w.get('title') or ''}")
            print("\n".join(lines))
        if mode != "--text-only":
            lines = []
            tree_lines(w, lines)
            print(f"-- tree of window {i}")
            print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
