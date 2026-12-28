"""Run the fault catalogue end to end.

    python -m tests.runtime_faults.run --out DIR [--subset fast|full] [--seed N] [--jobs N] [--quiet-findings]
    python -m tests.runtime_faults.run --validate DIR          re-check an existing run against this build
    python -m tests.runtime_faults.run --print-declaration     what declaration.json must say
    python -m tests.runtime_faults.run --out DIR --only K10,A06    development only: not evidence

DIR must not exist or be empty. ``--quiet-findings`` prints whether the evidence is valid and leaves the invariant verdicts in DIR (used in CI).

Exit status: 0 the evidence is valid (whatever the invariants came to: those are findings, listed and recorded); 1 the run is refused (a phase
or kill did not happen as declared, evidence does not hold, a negative control was not detected, ...); 2 nothing could be run.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import backends, driver, evidence
from .catalogue import CONTROLS, by_id

DEFAULT_SEED = 20261203


def _scenario(out: Path, sid: str, build: dict, seed: int, backend_name: str) -> dict:
    directory = out / "scenarios" / sid
    driver.run_scenario(by_id()[sid], backends.get(backend_name), directory, seed)
    return evidence.record_scenario(directory, by_id()[sid], build, seed, backend_name)


def run(out: Path, *, subset: str = "full", seed: int = DEFAULT_SEED, jobs: int = 4, backend_name: str = "native",
        quiet_findings: bool = False, only: "list | None" = None, echo=print) -> int:
    driver.posix_only()
    declaration = evidence.declared()
    out = Path(out).resolve()
    if out.exists() and any(out.iterdir()):
        echo(f"refused: {out} is not empty; every run gets its own directory")
        return 2
    out.mkdir(parents=True, exist_ok=True)
    build = evidence.build_info()
    ids = only or evidence.declared_ids(declaration, subset)
    started = time.time()
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        records = {r["id"]: r for r in pool.map(lambda sid: _scenario(out, sid, build, seed, backend_name), ids)}
        if only is None:
            def mutate(control):
                driver.run_scenario(by_id()[control.scenario], backends.get(backend_name), out / "controls" / control.id, seed,
                                    mutant=control.mutant, mutated=control.phases)
            list(pool.map(mutate, [c for c in CONTROLS if c.mutant]))
    controls = []
    for control in CONTROLS if only is None else ():
        result = evidence.control_result(out, control, records, build, backend_name)
        controls.append({"id": control.id, "defect": control.defect, "scenario": control.scenario, **result})
    evidence.write_json(out / "summary.json", {
        "subset": "only" if only else subset, "seed": seed, "backend": backend_name, "build": build,
        "declaration_sha256": evidence.sha256_file(evidence.DECLARATION), "declared_counts": declaration["counts"].get(subset),
        "scenarios": [records[i] for i in ids], "controls": controls, "duration_s": round(time.time() - started, 1)})
    echo(f"build {build['build_id'][:16]} commit {build['commit'][:12]}{' (dirty)' if build['dirty'] else ''} seed {seed} "
         f"backend {backend_name}: {len(ids)} scenarios in {time.time() - started:.0f}s")
    if not quiet_findings:
        for sid in ids:
            r = records[sid]
            tail = f"  failing: {', '.join(r['failed_invariants'])}" if r["failed_invariants"] else ""
            tail += f"  harness: {r['problems']}" if r["problems"] else ""
            echo(f"  {sid:4} {r['outcome']:13} {by_id()[sid].title}{tail}")
    if only:
        echo("development run (--only): not evidence")
        return 1 if any(r["problems"] for r in records.values()) else 0
    by_control = {c.id: c for c in CONTROLS}
    for c in controls:
        verdict = ("DETECTED" if by_control[c["id"]].expect == "fail" else "HELD") if c["detected"] else "NOT DETECTED"
        echo(f"  {c['id']} {verdict:12} {c['defect']}" + ("" if c["detected"] else f"  ({c['detail']})"))
    refusals = evidence.validate(out, build=evidence.build_info(), write=True)
    if refusals:
        echo(f"REFUSED: this run is not evidence ({len(refusals)} reasons)")
        for reason in refusals[:40]:
            echo(f"  - {reason}"[:600])
        return 1
    counts = declaration["counts"][subset]
    echo(f"VALID: {counts['scenarios']}/{counts['scenarios']} scenarios, {counts['invariant_checks']} invariant checks evaluated, "
         f"{sum(c['detected'] for c in controls)}/{counts['controls']} controls behaved as declared")
    if not quiet_findings:
        found = sum(bool(r["failed_invariants"]) for r in records.values())
        echo(f"findings: {found} of {len(records)} scenarios have a failing invariant")
    echo(f"records in {out}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tests.runtime_faults.run", description=__doc__.split("\n")[0])
    ap.add_argument("--out")
    ap.add_argument("--subset", choices=("fast", "full"), default="full")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
    ap.add_argument("--backend", default="native")
    ap.add_argument("--quiet-findings", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--validate")
    ap.add_argument("--print-declaration", action="store_true")
    a = ap.parse_args(argv)
    if a.print_declaration:
        print(json.dumps(evidence.declaration_of_catalogue(), indent=1, sort_keys=True))
        return 0
    try:
        if a.validate:
            refusals = evidence.validate(Path(a.validate))
            for reason in refusals:
                print(f"- {reason}"[:600])
            print("REFUSED" if refusals else "VALID")
            return 1 if refusals else 0
        if not a.out:
            ap.error("--out is required")
        only = [x for x in a.only.split(",") if x] or None
        return run(Path(a.out), subset=a.subset, seed=a.seed, jobs=a.jobs, backend_name=a.backend, quiet_findings=a.quiet_findings, only=only)
    except (evidence.Refused, ValueError, RuntimeError) as e:
        print(f"nothing was run: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
