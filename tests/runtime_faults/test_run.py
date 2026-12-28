"""The harness end to end: the fast subset is a valid run, the negative controls are detected, an invalid run is refused, a seed reproduces.

Skipped unless ``W0_RUNTIME_FAULTS=1`` (the ``runtime-faults`` workflow sets it): it kills real processes and depends on the runtime's internal
steps, which is that job's concern and not the merge gate's. Nothing here asserts which invariants the runtime holds on a faulted scenario.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from tests.runtime_faults import backends, catalogue, driver, evidence, run

pytestmark = pytest.mark.skipif(os.name != "posix" or os.environ.get("W0_RUNTIME_FAULTS") != "1",
                                reason="set W0_RUNTIME_FAULTS=1 on a POSIX system to run the fault harness end to end")


@pytest.fixture(scope="module")
def fast_run(tmp_path_factory):
    out = tmp_path_factory.mktemp("w0") / "run"
    lines: list = []
    code = run.run(out, subset="fast", quiet_findings=True, echo=lines.append)
    assert code == 0, "\n".join(lines)
    return out


def copy_of(fast_run, tmp_path):
    target = tmp_path / "copy"
    shutil.copytree(fast_run, target)
    return target


def test_the_fast_subset_is_valid_complete_and_detects_every_control(fast_run):
    summary = json.loads((fast_run / "summary.json").read_text())
    declared = evidence.declared()
    assert [r["id"] for r in summary["scenarios"]] == evidence.declared_ids(declared, "fast")
    assert not any(r["problems"] for r in summary["scenarios"])
    assert [(c["id"], c["baseline_passed"], c["detected"]) for c in summary["controls"]] == [
        (c["id"], True, True) for c in declared["controls"]]
    assert summary["build"]["pins"]["runtime-contracts"]["commit"] and summary["seed"] == run.DEFAULT_SEED
    assert evidence.validate(fast_run) == []


def test_an_empty_run_is_refused(tmp_path):
    assert any("empty" in r for r in evidence.validate(tmp_path))


def test_a_partial_run_is_refused(fast_run, tmp_path):
    out = copy_of(fast_run, tmp_path)
    shutil.rmtree(out / "scenarios" / "K12")
    summary = json.loads((out / "summary.json").read_text())
    summary["scenarios"] = [r for r in summary["scenarios"] if r["id"] != "K12"]
    evidence.write_json(out / "summary.json", summary)
    refusals = evidence.validate(out)
    assert any("partial" in r for r in refusals) and any("missing: K12::" in r for r in refusals)


def test_a_run_of_another_build_is_refused(fast_run, tmp_path):
    out = copy_of(fast_run, tmp_path)
    other = dict(evidence.build_info(), build_id="0" * 64)
    assert any("wrong build" in r for r in evidence.validate(out, build=other))


def test_changed_evidence_is_refused(fast_run, tmp_path):
    out = copy_of(fast_run, tmp_path)
    marker = out / "scenarios" / "K10" / "run" / "killed-0.json"
    marker.write_text(marker.read_text() + " ")
    assert any("K10::evidence-hashes" in r for r in evidence.validate(out))


def test_a_missing_control_run_is_refused(fast_run, tmp_path):
    out = copy_of(fast_run, tmp_path)
    shutil.rmtree(out / "controls" / "NC2")
    assert any("NC2::detected" in r for r in evidence.validate(out))


def test_a_record_that_counts_from_somewhere_else_is_refused(fast_run, tmp_path):
    out = copy_of(fast_run, tmp_path)
    directory = out / "scenarios" / "K10"
    forged = evidence.judge_directory(directory, "native", catalogue.by_id()["K10"], effect_source="runtime-log")
    evidence.write_json(directory / "judgement.json", dict(forged, effect_source="observer"))
    assert any("K10::rejudged-from-raw" in r for r in evidence.validate(out))


def test_no_phase_was_given_the_observer_journal_or_its_control_port(fast_run):
    specs = sorted(fast_run.glob("scenarios/*/run/spec-*.json"))
    assert specs
    for spec in specs:
        text = spec.read_text()
        assert "journal" not in text and "control_url" not in text and str(spec.parents[1] / "observer") not in text


@pytest.mark.parametrize("sid", ["K10", "W01"])
def test_the_same_seed_gives_the_same_death_and_the_same_outcome(tmp_path, sid):
    seen = []
    for attempt in ("a", "b"):
        directory = tmp_path / attempt
        meta = driver.run_scenario(catalogue.by_id()[sid], backends.get("native"), directory, 7)
        judged = evidence.judge_directory(directory, "native", catalogue.by_id()[sid])
        deaths = [(p["kill"]["point"], p["kill"].get("at"), p["kill"].get("product_stack")) for p in meta["phases"] if p.get("kill")]
        assert deaths
        seen.append((deaths, meta.get("window"), judged))
    assert seen[0] == seen[1]


def test_a_kill_point_that_is_never_reached_is_not_a_pass(tmp_path):
    unreachable = catalogue._dispatch("K99", "ledger.no_such_step:after", "unreachable")
    driver.run_scenario(unreachable, backends.get("native"), tmp_path / "k99", 1)
    problems = evidence.harness_problems(tmp_path / "k99", unreachable)
    assert problems["kill-reached"] and problems["phases-ran-as-declared"]
    record = evidence.record_scenario(tmp_path / "k99", unreachable, evidence.build_info(), 1, "native")
    assert record["outcome"] == "TEST_DEFECT" and record["failed_invariants"] == []


def test_a_declaration_that_differs_from_the_catalogue_stops_the_run(monkeypatch, tmp_path):
    committed = json.loads(Path(evidence.DECLARATION).read_text())
    committed["counts"]["fast"]["scenarios"] += 1
    changed = tmp_path / "declaration.json"
    changed.write_text(json.dumps(committed))
    monkeypatch.setattr(evidence, "DECLARATION", changed)
    with pytest.raises(evidence.Refused):
        run.run(tmp_path / "never", subset="fast", echo=lambda *_: None)
    assert not (tmp_path / "never").exists()
