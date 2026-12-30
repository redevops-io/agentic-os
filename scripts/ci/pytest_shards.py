"""Split the kernel suite (tests/) across the parallel shards of the `pytest` merge gate (.github/workflows/tests.yml).

Each shard runs its files SERIALLY, with the same flags and environment the single job used (`pytest -q -p no:cacheprovider ...`);
nothing here runs tests in parallel inside one runner. The split is by test FILE and deterministic: the same tree and the same shard
count always give the same assignment, every test file lands in exactly one shard, and a new file is picked up on its own (it is found
by walking tests/ the way pytest does, not read from a list). Files are packed by their measured duration (pytest_durations.json next to
this script, refreshed from the shards' JUnit files: see `durations`); a file with no measurement weighs the median, so a stale or missing
measurement only makes the shards less even, never drops or repeats a file.

Commands (standard library only, so the aggregating job needs no install):
  list     --shard K --of N         the files of shard K (1-based), one per line
  plan     --of N                   every shard's file count and estimated seconds
  check-collected --of N            run `pytest --collect-only` over tests/ and fail unless every file it collects is in exactly one shard
  merge-junit OUT FILE...           merge the shards' JUnit files into one (fails on a test id that two shards both ran)
  durations FILE...                 per-file seconds from JUnit files, as JSON (the content of pytest_durations.json)
  verdict                           fail unless every job in $NEEDS (the `needs` context as JSON) succeeded and every $REQUIRED job is there
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import statistics
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = "tests"
DURATIONS = Path(__file__).resolve().with_name("pytest_durations.json")
# pytest's defaults (no ini file in this repository sets python_files, norecursedirs, testpaths or addopts; tests/test_pytest_shards.py checks it)
PYTHON_FILES = ("test_*.py", "*_test.py")
NORECURSEDIRS = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}", "__pycache__")


def discover(root: Path = ROOT) -> list[str]:
    """Every test file pytest collects under tests/, as sorted posix paths relative to the repository root."""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root / TESTS):
        dirnames[:] = sorted(d for d in dirnames if not any(fnmatch.fnmatch(d, p) for p in NORECURSEDIRS)
                             and not (Path(dirpath, d, "pyvenv.cfg").exists()))
        for f in filenames:
            if any(fnmatch.fnmatch(f, p) for p in PYTHON_FILES):
                found.append(Path(dirpath, f).relative_to(root).as_posix())
    return sorted(found)


def load_durations(path: Path = DURATIONS) -> dict[str, float]:
    try:
        return {str(k): float(v) for k, v in json.loads(path.read_text(encoding="utf-8")).items()}
    except FileNotFoundError:
        return {}


def assign(files: list[str], shards: int, durations: dict[str, float] | None = None) -> list[list[str]]:
    """Longest-processing-time packing: heaviest file first, each to the currently lightest shard (ties: lowest shard). Deterministic."""
    if shards < 1:
        raise ValueError("at least one shard")
    files = sorted(set(files))
    durations = durations or {}
    known = [durations[f] for f in files if f in durations]
    default = statistics.median(known) if known else 1.0
    weight = {f: durations.get(f, default) for f in files}
    loads = [0.0] * shards
    out: list[list[str]] = [[] for _ in range(shards)]
    for f in sorted(files, key=lambda f: (-weight[f], f)):
        k = min(range(shards), key=lambda i: (loads[i], i))
        out[k].append(f)
        loads[k] += weight[f]
    return [sorted(s) for s in out]


def shard_files(shard: int, shards: int, root: Path = ROOT) -> list[str]:
    if not 1 <= shard <= shards:
        raise ValueError(f"shard {shard} is not in 1..{shards}")
    return assign(discover(root), shards, load_durations())[shard - 1]


def _file_of(classname: str, files: set[str]) -> str | None:
    parts = classname.split(".")
    for n in range(len(parts), 0, -1):
        cand = "/".join(parts[:n]) + ".py"
        if cand in files:
            return cand
    return None


def junit_durations(paths: list[str], files: list[str]) -> dict[str, float]:
    known = set(files)
    out: dict[str, float] = {}
    for p in paths:
        for tc in ET.parse(p).getroot().iter("testcase"):
            f = _file_of(tc.get("classname", ""), known)
            if f:
                out[f] = out.get(f, 0.0) + float(tc.get("time") or 0)
    return {f: round(out[f], 1) for f in sorted(out)}


def merge_junit(out: str, paths: list[str]) -> dict[str, int]:
    """One <testsuites> holding every shard's <testsuite>. A test id (classname + name) present in two files is an error: the split repeated it."""
    merged = ET.Element("testsuites")
    seen: dict[tuple[str, str], str] = {}
    dupes: list[str] = []
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for p in paths:
        root = ET.parse(p).getroot()
        suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
        for s in suites:
            for tc in s.iter("testcase"):
                key = (tc.get("classname", ""), tc.get("name", ""))
                if key in seen:
                    dupes.append(f"{key[0]}::{key[1]} ({seen[key]} and {p})")
                seen[key] = p
            for k in totals:
                totals[k] += int(s.get(k) or 0)
            merged.append(s)
    for k, v in totals.items():
        merged.set(k, str(v))
    ET.ElementTree(merged).write(out, encoding="utf-8", xml_declaration=True)
    if dupes:
        raise SystemExit("the same test ran in two shards:\n  " + "\n  ".join(dupes[:50]))
    return totals


def verdict(needs: dict, required: list[str]) -> list[str]:
    """Why the gate must fail ([] = it passes): a required job that is absent, or any job whose result is not exactly 'success'."""
    problems = [] if needs else ["no job result was given"]
    problems += [f"{j}: not in this run's needs" for j in required if j not in needs]
    problems += [f"{j}: {(v or {}).get('result')}" for j, v in sorted(needs.items()) if (v or {}).get("result") != "success"]
    return problems


def collected_files(env: dict | None = None) -> set[str]:
    r = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", TESTS],
                       cwd=ROOT, capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise SystemExit(f"collection failed (exit {r.returncode}):\n{r.stdout[-4000:]}\n{r.stderr[-4000:]}")
    return {line.split("::", 1)[0] for line in r.stdout.splitlines() if "::" in line}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list"); p.add_argument("--shard", type=int, required=True); p.add_argument("--of", type=int, required=True)
    p = sub.add_parser("plan"); p.add_argument("--of", type=int, required=True)
    p = sub.add_parser("check-collected"); p.add_argument("--of", type=int, required=True)
    p = sub.add_parser("merge-junit"); p.add_argument("out"); p.add_argument("files", nargs="*")
    p = sub.add_parser("durations"); p.add_argument("files", nargs="+")
    sub.add_parser("verdict")
    a = ap.parse_args(argv)

    if a.cmd == "list":
        print("\n".join(shard_files(a.shard, a.of)))
    elif a.cmd == "plan":
        d = load_durations()
        for i, s in enumerate(assign(discover(), a.of, d), 1):
            known = [d[f] for f in s if f in d]
            print(f"shard {i}/{a.of}: {len(s)} files, {sum(known):.0f}s measured, {len(s) - len(known)} unmeasured")
    elif a.cmd == "check-collected":
        files = discover()
        shards = assign(files, a.of, load_durations())
        flat = [f for s in shards for f in s]
        problems = []
        if len(flat) != len(set(flat)) or sorted(flat) != files:
            problems.append("the shards do not hold every discovered file exactly once")
        collected = collected_files()
        missing = sorted(collected - set(flat))
        if missing:
            problems.append("collected by pytest but in no shard: " + ", ".join(missing))
        print(f"{len(files)} test files discovered, {len(collected)} with collected tests, {a.of} shards: "
              + ", ".join(str(len(s)) for s in shards))
        idle = sorted(set(flat) - collected)
        if idle:
            print("in a shard but no test collected (module-level skip or empty): " + ", ".join(idle))
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 1
    elif a.cmd == "merge-junit":
        totals = merge_junit(a.out, a.files)
        print(json.dumps({"files": len(a.files), **totals}))
    elif a.cmd == "durations":
        print(json.dumps(junit_durations(a.files, discover()), indent=0, sort_keys=True))
    elif a.cmd == "verdict":
        needs = json.loads(os.environ.get("NEEDS") or "{}")
        required = os.environ.get("REQUIRED", "").split()
        problems = verdict(needs, required)
        for j, v in sorted(needs.items()):
            print(f"{j}: {(v or {}).get('result')}")
        if problems:
            print("the merge gate fails, not every part of it succeeded:\n  " + "\n  ".join(problems), file=sys.stderr)
            return 1
        print("every part of the merge gate succeeded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
