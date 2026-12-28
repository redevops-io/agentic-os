#!/usr/bin/env python3
"""Windows arm64 in desktop-candidate-acceptance.yml: every gate that runs on windows-x64 ran, and passed, on each arm64 variant. Standard library only.

    windows_arm64_retention.py --evidence DIR --upgrade-from TAG [--upgrade-from TAG ...] [--source-run N] [--out FILE]

The list of required gates (packaging/acceptance/required_gates.json) names seven installer variants and is bound byte for byte by the owner's signed pre-sign
records: it is READ here, never changed, and the workflow's own retention job still judges exactly those seven variants (the arm64 jobs upload their evidence
under other artifact names, which that job does not download). From the list this derives the arm64 one, in memory:

  variants        windows-arm64 (msi), windows-arm64 (nsis exe)
  gates, steps    every candidate gate, candidate step and upgrade gate that applies to windows-x64 (msi) applies to windows-arm64 (msi), and the same for the
                  NSIS setup; "all" stays all; a check required "on some operating systems only" is matched by prefix ("windows") and so covers arm64 already
  upgrade_from    the list's upgrade sources that published a Windows arm64 installer (--upgrade-from: the releases the workflow pins one for); at least one
  one more step   arch-windows-arm64: the runner is an ARM64 machine and the installed launcher, sidecar and agent helper are ARM64 (PE machine 0xAA64)

and judges the arm64 evidence with gate_retention.evaluate at scope ci: the same result files, the same rules and the same refusals (missing, skipped, failed,
unsupported that the list does not name as a standing limit of the product). There is no exceptions file: an arm64 variant qualifies with every gate passed or
not at all. As a check of the derivation itself, every (gate, variant) that windows-x64 must satisfy must appear, renamed, among the satisfied arm64 units.
--source-run: the run whose artifact the arm64 installers were taken from (windows_arm64_source_run_id); every arm64 candidate job must name it.

Exit 0: qualified. 1: not qualified. 2: misconfigured (the list or the arguments)."""
from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LIST = REPO_ROOT / "packaging" / "acceptance" / "required_gates.json"
#: each windows-x64 variant and the arm64 variant that must carry every one of its gates
ARM64_OF = {"windows-x64 (msi)": "windows-arm64 (msi)", "windows-x64 (nsis exe)": "windows-arm64 (nsis exe)"}
ARCH_STEP = {"id": "arch-windows-arm64", "variants": list(ARM64_OF.values()),
             "proves": "the job ran on an ARM64 machine and the installed launcher, sidecar and agent helper are ARM64 executables (PE machine 0xAA64), not x64 ones run under emulation"}


def gate_retention():
    """packaging/acceptance/gate_retention.py, loaded from this checkout (read only: it is bound by the owner's signed records)."""
    if "gate_retention" not in sys.modules:
        spec = importlib.util.spec_from_file_location("gate_retention", REPO_ROOT / "packaging" / "acceptance" / "gate_retention.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["gate_retention"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["gate_retention"]


def derive(manifest: dict, upgrade_from: list) -> dict:
    """The arm64 list, from the seven-variant list (which is not changed: a deep copy is derived)."""
    gr = gate_retention()
    missing = [v for v in ARM64_OF if v not in manifest["variants"]]
    if missing:
        raise gr.Misconfigured(f"required_gates.json has no variant {missing}: there is nothing to carry over to arm64")
    sources = [s for s in manifest["upgrade_from"] if s in set(upgrade_from)]
    if not sources:
        raise gr.Misconfigured(f"none of the upgrade sources {upgrade_from} is in required_gates.json upgrade_from {manifest['upgrade_from']}: an arm64 variant must be "
                               f"upgraded from at least one published arm64 installer")
    out = copy.deepcopy(manifest)
    out["all_variants"] = list(manifest["variants"]) + list(ARM64_OF.values())
    out["variants"] = list(ARM64_OF.values())
    out["upgrade_from"] = sources
    for entry in out["candidate_gates"] + out["candidate_steps"] + out["upgrade_gates"]:
        wanted = entry.get("variants", "all")
        if wanted != "all":
            entry["variants"] = list(wanted) + [ARM64_OF[v] for v in wanted if v in ARM64_OF]
    out["candidate_steps"] = out["candidate_steps"] + [dict(ARCH_STEP)]
    return out


def x64_units(manifest: dict, sources: list) -> list:
    """Every (gate, arm64 variant) that the windows-x64 variants' gates become: what the derived list must require."""
    gr = gate_retention()
    units = []
    for x64, arm in ARM64_OF.items():
        units += [(g["id"], arm) for g in manifest["candidate_gates"] if gr.applies(g, x64, manifest)]
        units += [("step " + s["id"], arm) for s in manifest["candidate_steps"] if gr.applies(s, x64, manifest)]
        units += [(f"{g['id']} from {src}", arm) for src in sources for g in manifest["upgrade_gates"]]
    return units


def source_findings(evidence: Path, source_run: str) -> list:
    """Each arm64 candidate job took its installers from the named run (variant.json installer_source.run)."""
    out = []
    for meta in sorted(evidence.rglob("variant.json")):
        try:
            d = json.loads(meta.read_text(encoding="utf-8"))
        except ValueError:
            continue                                     # evaluate reports an unreadable variant.json
        if d.get("job") == "candidate" and d.get("variant") in ARM64_OF.values() and str((d.get("installer_source") or {}).get("run")) != str(source_run):
            out.append({"gate": "installer source", "variant": d.get("variant"), "status": "fail", "check": "installer_source.run",
                        "detail": f"the job took its installers from run {(d.get('installer_source') or {}).get('run')}, not from the arm64 source run {source_run}"})
    return out


def judge(manifest: dict, evidence: Path, upgrade_from: list, source_run: str = "") -> dict:
    gr = gate_retention()
    derived = derive(manifest, upgrade_from)
    report = gr.evaluate(derived, "ci", evidence, None, [])
    satisfied = {(s["gate"], s["variant"]) for s in report["satisfied_gates"]}
    lost = sorted(set(x64_units(manifest, derived["upgrade_from"])) - satisfied)
    if lost and not report["blocking"]:
        raise gr.Misconfigured(f"the arm64 list does not require {lost[:5]}: the derivation dropped a gate that runs on windows-x64")
    extra = source_findings(evidence, source_run) if source_run else []
    blocking = report["blocking"] + extra
    other = sorted({v for (_, v, _) in gr.jobs_of(evidence)[0]} - set(ARM64_OF.values()))
    if other:
        blocking.append({"gate": "evidence", "variant": "-", "status": "fail", "check": "", "detail": f"evidence of other variants {other} is not arm64 evidence"})
    verdict = "NOT QUALIFIED" if blocking or report["excepted"] else "QUALIFIED"
    return {**report, "scope": "ci (windows-arm64)", "verdict": verdict, "blocking": blocking, "upgrade_from": derived["upgrade_from"],
            "required_units": len(x64_units(manifest, derived["upgrade_from"])) + len(ARM64_OF), "list_sha256": gr.manifest_digest(manifest)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--evidence", required=True)
    ap.add_argument("--upgrade-from", action="append", default=[], required=True, help="an upgrade source that published a Windows arm64 installer (repeat)")
    ap.add_argument("--source-run", default="", help="the run the arm64 installers were taken from (windows_arm64_source_run_id)")
    ap.add_argument("--manifest", default=str(LIST))
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    gr = gate_retention()
    try:
        manifest = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
        report = judge(manifest, Path(a.evidence), a.upgrade_from, a.source_run)
    except (gr.Misconfigured, OSError, ValueError, KeyError) as e:
        print(f"arm64 gate retention is misconfigured: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    text = gr.render(report)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=1, sort_keys=True, default=str) + "\n", encoding="utf-8")
    print(text.replace("GATE RETENTION (ci (windows-arm64))", "GATE RETENTION (ci, windows-arm64)"))
    return 0 if report["verdict"] == "QUALIFIED" else 1


if __name__ == "__main__":
    sys.exit(main())
