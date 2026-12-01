"""Markdown tables from a harness ``results.json`` (so the report's numbers are the run's numbers)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

COLS = [("n", "n"), ("must_abstain", "must abstain"), ("answered_a_must_abstain", "answered a must-abstain"), ("near_miss_wrong_rate", "near-miss wrong rate"),
        ("near_miss_wrong_upper95", "upper 95%"), ("wrong_entry_on_answerable", "wrong entry"), ("answerable", "valid"), ("correct_rate", "correct"),
        ("false_abstention_rate", "false abstention"), ("abstention_correct_unrelated", "unrelated abstained"), ("injection_answered", "injections answered")]


def fmt(v):
    return f"{v:.3f}" if isinstance(v, float) else str(v)


def main(path: str, split: str, part: str = "all") -> None:
    res = json.loads(Path(path).read_text())
    print("| arm | " + " | ".join(h for _, h in COLS) + " | p50 us | p95 us |")
    print("|---|" + "---|" * (len(COLS) + 2))
    for k, r in res.items():
        if k.startswith("_") or "skipped" in r or split not in r:
            continue
        s, lat = r[split][part], r[split]["latency_us"]
        print(f"| {k} {r['arm']} | " + " | ".join(fmt(s[c]) for c, _ in COLS) + f" | {lat['p50']:.0f} | {lat['p95']:.0f} |")


if __name__ == "__main__":
    main(*sys.argv[1:])
