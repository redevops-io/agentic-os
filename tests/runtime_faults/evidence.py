"""Evidence integrity: the declared catalogue, the build a result belongs to, the records and the checks that refuse a run.

Nothing new is invented where something exists:

* a scenario's result is a ``qa/v1`` ``RunManifest`` (runtime-contracts, at the pin of this tree), whose own rules refuse a PASS with an
  assertion unevaluated and bind every result to the declared assertion set;
* the harness's own checks are one result file in the shape ``packaging/acceptance/gate_retention.py`` reads, judged by its ``judge_gate``
  with the required check names taken from the declaration (``required_gates.json``, the desktop list, is neither read nor changed);
* a negative control counts only when its unmutated baseline passed and the named invariants fail (``fault_controls.py``'s discipline).

Two verdicts are kept apart. VALIDITY: did the run happen as declared, on this build, with evidence that hashes and re-judges to what is
recorded, and were all controls detected. FINDINGS: which invariants the runtime held. An invalid run says nothing about findings.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import platform
import subprocess
import sys
from pathlib import Path

from runtime_contracts.canonical import content_hash
from runtime_contracts.models.verification import Check, Determinism, Verdict
from runtime_contracts.qa.enums import Executor, Outcome, SkipReason
from runtime_contracts.qa.manifest import RunManifest, SkippedAssertion, VersionPin
from runtime_contracts.qa.records import AssertionResult
from runtime_contracts.qa.spec import ComponentRef

from . import backends, judge
from .catalogue import CONTROLS, PLANNED, SCENARIOS, Scenario, by_id

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
DECLARATION = HERE / "declaration.json"
GATE_RETENTION = REPO / "packaging" / "acceptance" / "gate_retention.py"
NOT_EVIDENCE = ("home", "tmp", "__pycache__")


class Refused(RuntimeError):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def write_json(path: Path, doc) -> None:
    Path(path).write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def read_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ── what is declared before a run ──────────────────────────────────────────
def declaration_of_catalogue() -> dict:
    """The declaration the catalogue amounts to. The committed ``declaration.json`` must equal it, or nothing runs."""
    def counts(chosen):
        return {"scenarios": len(chosen), "invariant_checks": sum(len(s.invariants) for s in chosen),
                "process_deaths": sum(p.dies for s in chosen for p in s.phases), "controls": len(CONTROLS)}

    return {
        "invariants": dict(judge.INVARIANTS),
        "scenarios": [{"id": s.id, "title": s.title, "fast": s.fast, "invariants": list(s.invariants), "digest": content_hash(_canonical(s))}
                      for s in SCENARIOS],
        "controls": [{"id": c.id, "scenario": c.scenario, "mutant": c.mutant, "must_fail": list(c.must_fail),
                      **({"expect": c.expect, "shows": list(c.shows)} if c.expect != "fail" else {})} for c in CONTROLS],
        "counts": {"full": counts(SCENARIOS), "fast": counts([s for s in SCENARIOS if s.fast])},
    }


def _canonical(scenario: Scenario):
    """A scenario as canonical-JSON input (that canonicalization refuses floats: they are written as strings)."""
    return json.loads(json.dumps(scenario.to_dict()), parse_float=str)


def declared() -> dict:
    if not DECLARATION.exists():
        raise Refused("there is no declaration.json: nothing is declared, so nothing can be run")
    committed = read_json(DECLARATION)
    if committed != declaration_of_catalogue():
        raise Refused("declaration.json and the catalogue differ: declare the change (python -m tests.runtime_faults.run --print-declaration)")
    return committed


def declared_ids(declaration: dict, subset: str) -> list:
    return [s["id"] for s in declaration["scenarios"] if subset == "full" or s["fast"]]


# ── the build a result belongs to ──────────────────────────────────────────
def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, check=True).stdout


def _tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file() and not any(part in NOT_EVIDENCE for part in path.relative_to(root).parts):
            h.update(f"{path.relative_to(root).as_posix()}\0{sha256_file(path)}\n".encode())
    return h.hexdigest()


def pin(distribution: str) -> dict:
    try:
        dist = importlib.metadata.distribution(distribution)
    except importlib.metadata.PackageNotFoundError:
        return {"installed": False}
    direct = json.loads(dist.read_text("direct_url.json") or "{}")
    return {"installed": True, "version": dist.version, "commit": (direct.get("vcs_info") or {}).get("commit_id", "")}


def build_info() -> dict:
    """What ran: the product files, the harness files and the installed contract pins. ``build_id`` is the hash of all of it."""
    body = {
        "commit": _git("rev-parse", "HEAD").strip(),
        "dirty": bool(_git("status", "--porcelain", "--", "agentic_os", "tests/runtime_faults").strip()),
        "product_digest": _tree_digest(REPO / "agentic_os"),
        "harness_digest": _tree_digest(HERE),
        "pins": {name: pin(name) for name in ("runtime-contracts", "context-runtime", "discovery-runtime")},
        "python": platform.python_version(),
        "platform": f"{sys.platform}-{platform.machine()}",
    }
    return {**body, "build_id": sha256_bytes(json.dumps(body, sort_keys=True).encode())}


# ── one scenario's record ──────────────────────────────────────────────────
def judge_directory(directory: Path, backend_name: str, scenario: Scenario, *, effect_source: str = "observer") -> dict:
    """The judgement of one run directory, from its raw records only."""
    backend = backends.get(backend_name)
    paths = backend.state_paths(Path(directory) / "run")
    meta = read_json(Path(directory) / "run-meta.json")
    journal = judge.read_journal(Path(directory) / "observer" / "journal.jsonl")
    log = judge.read_log(paths.event_log)
    ledger = judge.read_ledger(paths.ledger_db)
    return {"invariants": judge.judge(journal=journal, ledger=ledger, log=log, planned=PLANNED, invariants=scenario.invariants,
                                      revoked_at=meta.get("revoked_at"), effect_source=effect_source),
            "summary": judge.summary(journal, log, ledger),
            "effect_source": effect_source}


def harness_problems(directory: Path, scenario: Scenario) -> dict:
    """check name -> "" or what is wrong. These say whether the run measured what it declared; they are never about the product's verdict."""
    directory = Path(directory)
    meta = read_json(directory / "run-meta.json")
    out = {"phases-ran-as-declared": "", "kill-reached": "", "fault-delivered": "", "observer-independent": "", "product-under-test": ""}
    if [p["name"] for p in meta["phases"]] != [p.name for p in scenario.phases]:
        out["phases-ran-as-declared"] = "the phases that ran are not the declared ones"
    for phase, ran in zip(scenario.phases, meta["phases"]):
        if ran.get("skipped"):
            if not phase.when:
                out["phases-ran-as-declared"] = f"phase {ran['index']} was skipped without a condition"
            continue
        if not ran["ok"]:
            out["phases-ran-as-declared"] = f"phase {ran['index']} {ran['name']}: {ran['problem']}"
        if phase.dies:
            marker = ran.get("kill") or {}
            want = (phase.kill or {}).get("point") or ("external:provider-holds-reply" if phase.external_kill else "window:line")
            if marker.get("point") != want or ran["returncode"] != -9:
                out["kill-reached"] = f"phase {ran['index']}: wanted a death at {want}, got {marker.get('point')} (exit {ran['returncode']})"
    journal = judge.read_journal(directory / "observer" / "journal.jsonl")
    for phase in scenario.phases:
        for rule in phase.rules or ():
            hit = [r for r in journal if r["event"] == "received" and r["mode"] == rule["mode"] and r["capability"] == rule["capability"]]
            if not hit:
                out["fault-delivered"] = f"no request met the declared provider mode {rule['mode']}"
            elif rule["mode"] == "reorder":
                answered = next((r["n"] for r in journal if r["event"] == "replied" and r["request"] == hit[0]["n"]), 0)
                if not any(r["event"] == "replied" and r["request"] != hit[0]["n"] and hit[0]["n"] < r["n"] < answered for r in journal):
                    out["fault-delivered"] = "no other reply overtook the held one: nothing was out of order"
        if phase.external_kill and not any(r["event"] == "received" and r["mode"] == "hold" for r in journal):
            out["fault-delivered"] = "the provider never held a reply"
        if phase.gone:
            actions = [r["action"] if r["event"] == "control" else r["event"] for r in journal]
            if "gone" not in actions or "received" in actions[actions.index("gone"):actions.index("back")]:
                out["fault-delivered"] = "the provider was reachable while it was declared gone"
    state = meta.get("observer_state") or {}
    if state.get("non_stdlib_modules") != [] or state.get("product_importable") is not False or state.get("site_packages_on_path") is not False:
        out["observer-independent"] = f"the observer is not stdlib-only: {state}"
    paths = {(p.get("result") or {}).get("product_path") for p in meta["phases"] if p.get("result")}
    if paths - {str(REPO / "agentic_os")}:
        out["product-under-test"] = f"a phase ran a different copy of the product: {sorted(map(str, paths))}"
    return out


def manifest_for(scenario: Scenario, judgement: dict, problems: dict, build: dict, seed: int, journal_sha256: str, backend) -> RunManifest:
    run_id = f"w0-{scenario.id}-{backend.name}-{seed}"
    declared_set = list(scenario.invariants)
    set_hash = content_hash({"schema_id": "w0-invariants", "assertions": {i: judge.INVARIANTS[i] for i in declared_set}})
    broken = any(problems.values())
    results = ()
    if not broken:
        results = tuple(AssertionResult(
            assertion_id=name, assertion_set_hash=set_hash, expected_hash=content_hash({"holds": True}), executor=Executor.SCRIPT,
            verifier=ComponentRef(id="w0-judge", version="1"),
            check=Check(check_id=name, verdict=Verdict.PASS if judgement["invariants"][name]["holds"] else Verdict.FAIL,
                        determinism=Determinism.DETERMINISTIC, evidence_refs=(f"observer-journal@1#sha256:{journal_sha256}",)),
            actual=judgement["invariants"][name]["observed"]) for name in declared_set)
    failed = any(r.verdict is Verdict.FAIL for r in results)
    versions = [VersionPin(component="agentic-os", version="0.4.34", revision=build["commit"])]
    versions += [VersionPin(component=name, version=p["version"], revision=p["commit"] or None)
                 for name, p in build["pins"].items() if p["installed"]]
    return RunManifest(
        run_id=run_id, spec_ref=f"w0.{scenario.id}@{content_hash(_canonical(scenario))}", assertion_set_hash=set_hash,
        adapter=ComponentRef(id=f"backend-{backend.name}", version=backend.version),
        egress_policy_id="sha256:" + sha256_bytes(b"loopback only"), redaction_policy_id="sha256:" + sha256_bytes(b"synthetic data only"),
        trace_id=sha256_bytes(run_id.encode())[:32], recovery_enabled=False, model_recovery_enabled=False,
        assertions_declared=tuple(declared_set), assertions_executed=() if broken else tuple(declared_set),
        assertions_skipped=tuple(SkippedAssertion(assertion_id=i, reason_code=SkipReason.NOT_REACHED) for i in declared_set) if broken else (),
        outcome=Outcome.TEST_DEFECT if broken else Outcome.PRODUCT_FAIL if failed else Outcome.PASS,
        versions=tuple(versions), seeds=(seed,), assertion_results=results)


def evidence_files(directory: Path) -> dict:
    directory = Path(directory)
    out = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if path.is_file() and relative.as_posix() != "evidence.json" and not any(part in NOT_EVIDENCE for part in relative.parts):
            out[relative.as_posix()] = sha256_file(path)
    return out


def record_scenario(directory: Path, scenario: Scenario, build: dict, seed: int, backend_name: str) -> dict:
    directory = Path(directory)
    backend = backends.get(backend_name)
    judgement = judge_directory(directory, backend_name, scenario)
    problems = harness_problems(directory, scenario)
    write_json(directory / "judgement.json", judgement)
    manifest = manifest_for(scenario, judgement, problems, build, seed, sha256_file(directory / "observer" / "journal.jsonl"), backend)
    write_json(directory / "manifest.json", manifest.to_json())
    write_json(directory / "evidence.json", evidence_files(directory))
    meta = read_json(directory / "run-meta.json")
    return {"id": scenario.id, "outcome": manifest.outcome.value, "manifest_hash": manifest.content_hash,
            "evidence_sha256": sha256_file(directory / "evidence.json"),
            "observer_journal_sha256": sha256_file(directory / "observer" / "journal.jsonl"),
            "kill_points": [p.get("kill", {}).get("point") for p in meta["phases"] if p.get("kill")],
            "seed": seed, "problems": {k: v for k, v in problems.items() if v},
            "failed_invariants": [] if any(problems.values()) else [k for k, v in judgement["invariants"].items() if not v["holds"]]}


def rejudge_problems(directory: Path, scenario: Scenario, recorded: dict, backend_name: str) -> list:
    """The recorded judgement against one computed again from the raw records. A count taken from anywhere else shows here."""
    fresh = json.loads(json.dumps(judge_directory(directory, backend_name, scenario)))
    recorded = json.loads(json.dumps(recorded))
    out = []
    if recorded.get("effect_source") != "observer":
        out.append(f"effects were counted from {recorded.get('effect_source')!r}, not from the observer")
    for part in ("invariants", "summary"):
        if recorded.get(part) != fresh[part]:
            names = [k for k in fresh[part] if (recorded.get(part) or {}).get(k) != fresh[part][k]]
            out.append(f"recorded {part} differ from the raw records: {names}")
    return out


# ── negative controls ──────────────────────────────────────────────────────
def control_result(out_dir: Path, control, records: dict, build: dict, backend_name: str) -> dict:
    """{"baseline_passed", "detected", "detail"} for one control, computed from the run directories."""
    out_dir = Path(out_dir)
    scenario = by_id()[control.scenario]
    baseline_dir = out_dir / "scenarios" / scenario.id
    baseline = records.get(scenario.id) or {}
    baseline_passed = baseline.get("outcome") == Outcome.PASS.value and not baseline.get("problems")
    if not baseline_passed:
        return {"baseline_passed": False, "detected": False,
                "detail": f"the baseline {scenario.id} did not pass ({baseline.get('outcome')}): the control proves nothing"}
    if control.mutant:
        directory = out_dir / "controls" / control.id
        problems = {k: v for k, v in harness_problems(directory, scenario).items() if v}
        meta = read_json(directory / "run-meta.json")
        if meta.get("mutant") != control.mutant:
            problems["mutant"] = "the mutant was not applied"
        if problems:
            return {"baseline_passed": True, "detected": False, "detail": f"the mutated run is not usable: {problems}"}
        judged = judge_directory(directory, backend_name, scenario)["invariants"]
        failing = [k for k, v in judged.items() if not v["holds"]]
        if control.expect == "hold":                 # one barrier removed: nothing may break, and the barrier that was left must have acted
            logged = {e.get("type") for e in judge.read_log(backends.get(backend_name).state_paths(directory / "run").event_log)["events"]}
            missing = [name for name in control.shows if name not in logged]
            return {"baseline_passed": True, "detected": not failing and not missing,
                    "detail": f"failing: {failing}; not in the log: {missing}"}
        detected = all(name in failing for name in control.must_fail)
        return {"baseline_passed": True, "detected": detected, "detail": f"failing: {failing}"}
    # a defect of the judge: it counts from the runtime's log. The record it makes must be refused, on a clean run and on one with a duplicate.
    targets = [(baseline_dir, scenario)]
    duplicated = out_dir / "controls" / "NC1"
    if duplicated.is_dir():
        targets.append((duplicated, by_id()[next(c.scenario for c in CONTROLS if c.id == "NC1")]))
    refused, hidden = [], None
    for directory, target in targets:
        forged = judge_directory(directory, backend_name, target, effect_source="runtime-log")
        refused.append(bool(rejudge_problems(directory, target, {**forged, "effect_source": "observer"}, backend_name)))
        if directory == duplicated:
            truth = judge_directory(directory, backend_name, target)["invariants"]["effect_once_per_step"]["holds"]
            hidden = forged["invariants"]["effect_once_per_step"]["holds"] and not truth
    return {"baseline_passed": True, "detected": len(targets) == 2 and all(refused) and bool(hidden),
            "detail": f"forged records refused: {refused}; the mutated count would have hidden a duplicate effect: {hidden}"}


# ── the run's own checks, judged by the release gate's logic ───────────────
def check_names(declaration: dict, subset: str) -> list:
    names = [f"{sid}::{check}" for sid in declared_ids(declaration, subset)
             for check in ("phases-ran-as-declared", "kill-reached", "fault-delivered", "observer-independent", "product-under-test",
                           "evidence-hashes", "rejudged-from-raw", "record-is-declared")]
    return names + [f"{c['id']}::{check}" for c in declaration["controls"] for check in ("baseline-passed", "detected")]


def gate_retention():
    spec = importlib.util.spec_from_file_location("w0_gate_retention", GATE_RETENTION)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def harness_gate(declaration: dict, subset: str) -> dict:
    names = check_names(declaration, subset)
    return {"id": "w0-harness", "file": "checks.json", "kind": "checks", "class": "source-test", "list": "checks", "ok": "ok",
            "proves": "the declared fault scenarios ran on this build, their evidence re-judges, and every negative control is detected",
            "min_pass": len(names), "required": names}


def validate(out_dir: Path, *, build: "dict | None" = None, write: bool = False) -> list:
    """Why this run must be refused; [] when it is valid. Everything is recomputed: a summary is never taken at its word."""
    out_dir = Path(out_dir)
    declaration = declared()
    build = build or build_info()
    summary_path = out_dir / "summary.json"
    if not summary_path.is_file():
        return ["there is no summary.json: an empty run proves nothing"]
    summary = read_json(summary_path)
    refusals = []
    if summary.get("declaration_sha256") != sha256_file(DECLARATION):
        refusals.append("the run was made under another declaration")
    if (summary.get("build") or {}).get("build_id") != build["build_id"]:
        refusals.append("wrong build: the run was made with different product files, harness files, commit or pins")
    subset, backend_name, seed = summary.get("subset"), summary.get("backend"), summary.get("seed")
    if subset not in ("fast", "full"):
        return refusals + ["the summary names no declared subset"]
    want = declared_ids(declaration, subset)
    records = {r["id"]: r for r in summary.get("scenarios", [])}
    if sorted(r["id"] for r in summary.get("scenarios", [])) != sorted(want):
        refusals.append(f"partial or undeclared run: declared {len(want)} scenarios, recorded {len(summary.get('scenarios', []))}")
    checks: dict = {}
    evaluated = 0
    scenarios = by_id()
    for sid in want:
        directory, record, scenario = out_dir / "scenarios" / sid, records.get(sid), scenarios[sid]
        if record is None or not (directory / "evidence.json").is_file():
            continue                                                  # its checks are missing: judge_gate reports each
        for name, problem in harness_problems(directory, scenario).items():
            checks[f"{sid}::{name}"] = problem
        listed = read_json(directory / "evidence.json")
        checks[f"{sid}::evidence-hashes"] = ("" if listed == evidence_files(directory) and record["evidence_sha256"] == sha256_file(directory / "evidence.json")
                                             else "an evidence file was changed, added or removed after the run")
        checks[f"{sid}::rejudged-from-raw"] = "; ".join(rejudge_problems(directory, scenario, read_json(directory / "judgement.json"), backend_name))
        try:
            manifest = RunManifest.from_json(read_json(directory / "manifest.json"))
            evaluated += len(manifest.assertions_executed)
            again = manifest_for(scenario, judge_directory(directory, backend_name, scenario), harness_problems(directory, scenario),
                                 summary["build"], seed, sha256_file(directory / "observer" / "journal.jsonl"), backends.get(backend_name))
            same = manifest.content_hash == record["manifest_hash"] == again.content_hash
            checks[f"{sid}::record-is-declared"] = "" if same else "the qa/v1 record is not what the raw records and declaration give"
        except Exception as e:  # noqa: BLE001
            checks[f"{sid}::record-is-declared"] = f"the qa/v1 record does not load: {type(e).__name__}: {e}"
    for control in CONTROLS:
        try:
            result = control_result(out_dir, control, records, build, backend_name)
        except Exception as e:  # noqa: BLE001
            result = {"baseline_passed": False, "detected": False, "detail": f"{type(e).__name__}: {e}"}
        checks[f"{control.id}::baseline-passed"] = "" if result["baseline_passed"] else result["detail"]
        checks[f"{control.id}::detected"] = "" if result["detected"] else result["detail"]
    expected = declaration["counts"][subset]["invariant_checks"]
    if evaluated != expected:
        refusals.append(f"{evaluated} invariant checks were evaluated; {expected} were declared")
    document = {"checks": [{"id": k, "ok": not v, **({"detail": v} if v else {})} for k, v in sorted(checks.items())]}
    target = out_dir / ("checks.json" if write else "checks.revalidated.json")
    write_json(target, document)
    gate, module = harness_gate(declaration, subset), gate_retention()
    refusals += [f"the harness gate is not well formed: {p}" for p in module.expectation_problems(gate)]
    details = {k: v for k, v in checks.items() if v}
    refusals += [f"{f['status']}: {f['check'] or f['detail']}" + (f": {details[f['check']]}" if f["check"] in details else "")
                 for f in module.judge_gate(gate, target, "linux")]
    return refusals
