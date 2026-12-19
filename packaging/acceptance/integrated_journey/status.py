#!/usr/bin/env python3
"""A step x platform table (Markdown) from one or more journey.json files, for a job summary or a status page.

    python3 status.py <journey.json | evidence dir> [...]

Each cell is PASS, FAIL, or BLOCKED (failed because a step it needs failed: it did not run); a footnote per first failure says why.
In a run that is not a qualifying one (verdict REHEARSAL), a passed step reads "rehearsal pass", never PASS, and its column header
says REHEARSAL, so no cell of a development run can be read as a qualifying result.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def load(p: str) -> dict:
    path = Path(p)
    if path.is_dir():
        path = path / "journey.json"
    return json.loads(path.read_text(encoding="utf-8"))


def qualifying(d: dict) -> bool:
    return d.get("verdict") != "REHEARSAL" and d.get("qualifying") is not False


def cell(s: dict, qualifying_run: bool = True) -> str:
    if s["status"] == "pass":
        return "PASS" if qualifying_run else "rehearsal pass"
    if s.get("blocked_by"):
        return "BLOCKED"
    return "FAIL" if s["status"] == "fail" else s["status"].upper()


def table(docs: list) -> str:
    order = [s["id"] for s in docs[0]["steps"]]
    head = "| step | " + " | ".join(d["platform"] + ("" if qualifying(d) else " (REHEARSAL, not qualifying)") for d in docs) + " |"
    rows = [head, "|" + "---|" * (1 + len(docs))]
    notes = []
    for sid in order:
        cells = []
        for d in docs:
            s = next((x for x in d["steps"] if x["id"] == sid), None)
            if s is None:
                cells.append("-")
                continue
            c = cell(s, qualifying(d))
            if c == "FAIL":
                notes.append(f"- {d['platform']} `{sid}`: {str(s.get('detail', ''))[:300]}")
                c = f"FAIL[{len(notes)}]"
            cells.append(c)
        rows.append(f"| {sid} | " + " | ".join(cells) + " |")
    tail = ["", "| run | installer | model | passed | verdict |", "|---|---|---|---|---|"]
    for d in docs:
        m = d.get("model_server") or {}
        tail.append(f"| {d['platform']} | {(d.get('installer') or {}).get('name', '?')} ({str((d.get('installer') or {}).get('sha256', ''))[:12]}) | "
                    f"{m.get('kind', '?')} {m.get('served_model_name', '')} | {d['summary']['passed']}/{d['summary']['total']} | {d['verdict']} |")
    return "\n".join(rows + tail + ([""] + [f"[{i + 1}] " + n[2:] for i, n in enumerate(notes)] if notes else []))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    print(table([load(p) for p in sys.argv[1:]]))
