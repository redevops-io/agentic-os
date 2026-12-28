#!/usr/bin/env python3
"""Is the Python that runs demo_isolation.py able to derive EVERY sentinel? It must have what the app ships.

  sentinel_preflight.py --out sentinel-env.json          (run it with the same interpreter that runs demo_isolation.py)

demo_isolation.py also takes sentinels from the sample provider's own functions, imported in this process. When that import fails it carries
on without them and says nothing: on the candidate-acceptance runners, which had a bare Python, it watched 388 sentinels where the shipped
set of dependencies gives 421, with half of the curated-help vocabulary. This check fails instead. It only reads demo_isolation.py."""
from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
MIN_FIXTURE_OBJECTS = 26
RESULTS: list = []


def check(name: str, ok: bool, detail: object = "") -> None:
    RESULTS.append({"check": name, "status": "pass" if ok else "fail", "detail": str(detail)[:400]})
    print(("PASS " if ok else "FAIL ") + name + "  " + str(detail)[:300], flush=True)


def shipped_connectors_pin() -> str:
    with open(os.path.join(REPO, "packaging", "git-pins.json"), encoding="utf-8") as fh:
        doc = json.load(fh)

    def find(node):
        if isinstance(node, dict):
            if node.get("name") == "redevops-connectors":
                return node
            node = list(node.values())
        if isinstance(node, list):
            for item in node:
                hit = find(item)
                if hit:
                    return hit
        return None
    entry = find(doc) or {}
    for key in ("tag", "version", "ref"):
        m = re.search(r"(\d+\.\d+\.\d+)", str(entry.get(key, "")))
        if m:
            return m.group(1)
    return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    sys.path.insert(0, REPO)
    why = ""
    try:
        from agentic_os import projects_api  # noqa: F401
        from agentic_os.stack_knowledge import STACK_KNOWLEDGE  # noqa: F401
    except Exception as e:  # noqa: BLE001
        why = f"{type(e).__name__}: {e}"
    check("the sample provider and the curated help can be imported by the gate's own Python", not why, why)
    spec = importlib.util.spec_from_file_location("demo_isolation", os.path.join(HERE, "demo_isolation.py"))
    di = importlib.util.module_from_spec(spec)
    sys.modules["demo_isolation"] = di
    spec.loader.exec_module(di)
    fixtures = di._provider_fixtures()
    check(f"the sample provider's in-process fixtures load (at least {MIN_FIXTURE_OBJECTS})", len(fixtures) >= MIN_FIXTURE_OBJECTS, f"{len(fixtures)} objects")
    want = shipped_connectors_pin()
    try:
        have = importlib.metadata.version("redevops-connectors")
    except importlib.metadata.PackageNotFoundError:
        have = ""
    check("the connectors the app ships are installed, at the shipped version", bool(want) and have == want, f"installed {have or 'none'}, shipped {want or 'unreadable pin'}")
    missing = [m for m in ("duckdb", "pypdf") if importlib.util.find_spec(m) is None]
    check("the other extras the app ships are installed", not missing, f"missing {missing}" if missing else "duckdb, pypdf")
    failed = sum(r["status"] == "fail" for r in RESULTS)
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump({"platform": platform.platform(), "python": sys.version.split()[0], "results": RESULTS, "summary": {"pass": len(RESULTS) - failed, "fail": failed}}, fh, indent=1)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
