"""The split of the kernel suite across the shards of the `pytest` merge gate (scripts/ci/pytest_shards.py, .github/workflows/tests.yml).

What must hold: every test file runs in exactly one shard, the split is deterministic and picks up new files on its own, each shard runs its
files with the flags the single job used, and the required check `pytest` fails unless every part of the gate succeeded (a failed, cancelled,
timed-out or skipped shard included). Static except for one small subprocess run of the script; nothing is contacted.
"""
from __future__ import annotations

import importlib.util
import json
import random
import re
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ci" / "pytest_shards.py"
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"

_spec = importlib.util.spec_from_file_location("pytest_shards", SCRIPT)
shards = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shards)


def _jobs() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _tracked_test_files() -> list[str]:
    """An independent listing: what git tracks under tests/ that matches pytest's default file patterns."""
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--", "tests"], capture_output=True, text=True, check=True).stdout.split()
    return sorted(f for f in out if re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", f))


# ── the split ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_pytest_discovery_is_the_default_one_the_script_reproduces():
    """The script walks tests/ with pytest's DEFAULT patterns; that is only right while no configuration changes them."""
    for name in ("pytest.ini", "tox.ini", "setup.cfg", "tests/pytest.ini"):
        assert not (ROOT / name).exists() or "[pytest]" not in (ROOT / name).read_text(encoding="utf-8") and "[tool:pytest]" not in (ROOT / name).read_text(encoding="utf-8"), name
    assert "pytest" not in tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8")).get("tool", {}), \
        "pyproject.toml configures pytest: make scripts/ci/pytest_shards.py honour it (python_files, testpaths, norecursedirs, addopts)"
    conftests = [p for p in (ROOT / "tests").rglob("conftest.py")]
    for c in conftests:
        text = c.read_text(encoding="utf-8")
        assert not re.search(r"\bcollect_ignore(_glob)?\b|def pytest_ignore_collect|def pytest_collect_file", text), \
            f"{c.relative_to(ROOT)} changes which files are collected: make scripts/ci/pytest_shards.py honour it"


def test_the_script_finds_every_tracked_test_file():
    found = shards.discover()
    assert found == sorted(set(found))
    tracked = _tracked_test_files()
    assert set(tracked) <= set(found), f"tracked test files the shards would not run: {sorted(set(tracked) - set(found))}"
    assert len(found) > 900, len(found)              # tests/ holds about a thousand test files: a walk that found few is broken


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 8])
def test_every_test_file_is_in_exactly_one_shard(n):
    files = shards.discover()
    split = shards.assign(files, n, shards.load_durations())
    assert len(split) == n
    flat = [f for s in split for f in s]
    assert sorted(flat) == files and len(flat) == len(set(flat))
    assert all(split), "an empty shard"


def test_the_listed_shards_are_the_assignment_and_cover_every_file():
    """What the workflow step actually runs: `list --shard K --of N` for K = 1..N."""
    files = shards.discover()
    listed = [shards.shard_files(k, 4) for k in range(1, 5)]
    flat = [f for s in listed for f in s]
    assert sorted(flat) == files and len(flat) == len(set(flat))
    with pytest.raises(ValueError):
        shards.shard_files(0, 4)
    with pytest.raises(ValueError):
        shards.shard_files(5, 4)


def test_the_split_is_deterministic_and_independent_of_input_order():
    files = shards.discover()
    durations = shards.load_durations()
    first = shards.assign(files, 4, durations)
    shuffled = files[:]
    random.Random(7).shuffle(shuffled)
    assert shards.assign(shuffled, 4, durations) == first
    assert shards.assign(list(reversed(files)), 4, dict(reversed(list(durations.items())))) == first


def test_the_list_command_prints_the_same_files_every_time():
    def run():
        return subprocess.run([sys.executable, "-I", str(SCRIPT), "list", "--shard", "2", "--of", "4"], cwd=ROOT,
                              capture_output=True, text=True, check=True).stdout.split()
    a, b = run(), run()
    assert a == b == shards.shard_files(2, 4)


def test_a_new_file_lands_in_exactly_one_shard(tmp_path):
    (tmp_path / "tests" / "sub").mkdir(parents=True)
    (tmp_path / "tests" / ".hidden").mkdir()
    (tmp_path / "tests" / "__pycache__").mkdir()
    for f in ("tests/test_a.py", "tests/b_test.py", "tests/sub/test_c.py", "tests/helper.py", "tests/.hidden/test_x.py",
              "tests/__pycache__/test_y.py", "tests/sub/_conf.py"):
        (tmp_path / f).write_text("")
    found = shards.discover(tmp_path)
    assert found == ["tests/b_test.py", "tests/sub/test_c.py", "tests/test_a.py"]
    (tmp_path / "tests" / "test_new.py").write_text("")
    after = shards.assign(shards.discover(tmp_path), 2, {"tests/test_a.py": 5.0})
    assert [f for s in after for f in s].count("tests/test_new.py") == 1
    assert sorted(f for s in after for f in s) == sorted(found + ["tests/test_new.py"])


def test_packing_follows_the_measured_durations():
    files = [f"tests/test_{i}.py" for i in range(6)]
    split = shards.assign(files, 2, {"tests/test_0.py": 100.0, "tests/test_1.py": 60.0, "tests/test_2.py": 40.0})
    # 100 alone vs 60+40; the three unmeasured files weigh the median (60) and are spread too
    loads = [sum({"tests/test_0.py": 100, "tests/test_1.py": 60, "tests/test_2.py": 40}.get(f, 60) for f in s) for s in split]
    assert abs(loads[0] - loads[1]) <= 60
    assert sorted(f for s in split for f in s) == files


def test_the_committed_durations_name_only_files_that_exist():
    durations = shards.load_durations()
    stale = sorted(set(durations) - set(shards.discover()))
    # a stale entry is harmless to coverage (it is never assigned), but it means the file was not refreshed: keep it honest
    assert not stale, f"pytest_durations.json names files that no longer exist (refresh it): {stale[:10]}"
    assert all(isinstance(v, float) and v >= 0 for v in durations.values())


def test_durations_and_merge_read_pytest_junit(tmp_path):
    a = tmp_path / "a.xml"
    b = tmp_path / "b.xml"
    a.write_text('<testsuites><testsuite name="pytest" tests="2" failures="0" errors="0" skipped="1">'
                 '<testcase classname="tests.test_x" name="t1" time="1.5"/>'
                 '<testcase classname="tests.conformance.test_y.TestK" name="t2" time="2.0"><skipped/></testcase></testsuite></testsuites>')
    b.write_text('<testsuites><testsuite name="pytest" tests="1" failures="1" errors="0" skipped="0">'
                 '<testcase classname="tests.test_z" name="t3" time="0.25"><failure/></testcase></testsuite></testsuites>')
    files = ["tests/test_x.py", "tests/conformance/test_y.py", "tests/test_z.py"]
    assert shards.junit_durations([str(a), str(b)], files) == {"tests/conformance/test_y.py": 2.0, "tests/test_x.py": 1.5, "tests/test_z.py": 0.2}
    out = tmp_path / "merged.xml"
    totals = shards.merge_junit(str(out), [str(a), str(b)])
    assert totals == {"tests": 3, "failures": 1, "errors": 0, "skipped": 1}
    assert len(list(ET.parse(out).getroot().iter("testcase"))) == 3
    with pytest.raises(SystemExit, match="the same test ran in two shards"):
        shards.merge_junit(str(tmp_path / "dup.xml"), [str(a), str(a)])


# ── the verdict of the required check ─────────────────────────────────────────────────────────────────────────────────────────────────────

REQUIRED = ["pytest-kernel", "pytest-kernel-coverage", "pytest-apps"]


def _needs(**results):
    return {j: {"result": results.get(j.replace("-", "_"), "success"), "outputs": {}} for j in REQUIRED}


def test_the_verdict_passes_only_when_every_part_succeeded():
    assert shards.verdict(_needs(), REQUIRED) == []


@pytest.mark.parametrize("job", REQUIRED)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", "timed_out", None, ""])
def test_the_verdict_fails_on_any_non_success(job, result):
    needs = _needs()
    needs[job]["result"] = result
    assert shards.verdict(needs, REQUIRED), (job, result)


def test_the_verdict_fails_when_a_required_part_is_absent_or_nothing_is_given():
    needs = _needs()
    del needs["pytest-kernel"]
    assert shards.verdict(needs, REQUIRED)
    assert shards.verdict({}, REQUIRED)
    assert shards.verdict({}, [])


@pytest.mark.parametrize("result,code", [("success", 0), ("failure", 1), ("cancelled", 1), ("skipped", 1)])
def test_the_verdict_command_exit_code(result, code):
    needs = _needs()
    needs["pytest-kernel"]["result"] = result
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "verdict"], cwd=ROOT, capture_output=True, text=True,
                       env={"NEEDS": json.dumps(needs), "REQUIRED": " ".join(REQUIRED), "PATH": "/usr/bin:/bin"})
    assert r.returncode == code, r.stdout + r.stderr


# ── the workflow ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_required_check_is_the_aggregating_pytest_job():
    jobs = _jobs()
    gate = jobs["pytest"]
    assert gate.get("name", "pytest") == "pytest"
    # no other job may produce a check named `pytest` (branch protection would match both)
    assert [k for k, j in jobs.items() if j.get("name", k) == "pytest"] == ["pytest"]
    assert re.fullmatch(r"\$\{\{\s*always\(\)\s*\}\}", str(gate.get("if", ""))), "the gate must run (and fail) even when a part did not"
    assert sorted(gate["needs"]) == sorted(REQUIRED)
    parts = {k for k, j in jobs.items() if k.startswith("pytest-")}
    assert parts == set(REQUIRED), f"every pytest-* job is a part of the gate: {sorted(parts)}"
    verdict = [s for s in gate["steps"] if "verdict" in str(s.get("run", ""))]
    assert len(verdict) == 1 and verdict == [gate["steps"][-1]]
    step = verdict[0]
    assert re.fullmatch(r"\$\{\{\s*always\(\)\s*\}\}", str(step.get("if", "")))
    assert re.fullmatch(r"\$\{\{\s*toJSON\(needs\)\s*\}\}", step["env"]["NEEDS"])
    assert sorted(step["env"]["REQUIRED"].split()) == sorted(gate["needs"])
    assert "continue-on-error" not in step
    assert all(not str(s.get("continue-on-error", "")).lower() == "true" for s in gate["steps"] if s is not verdict[0] and "run" in s)


def test_the_shards_agree_with_the_script_and_run_like_the_single_job():
    kernel = _jobs()["pytest-kernel"]
    n = int(kernel["env"]["SHARDS"])
    assert kernel["strategy"]["matrix"]["shard"] == list(range(1, n + 1))
    assert kernel["strategy"]["fail-fast"] is False
    assert f"/{n}" in kernel["name"]
    assert int(_jobs()["pytest-kernel-coverage"]["env"]["SHARDS"]) == n
    assert 15 <= kernel["timeout-minutes"] <= 60
    run = next(s["run"] for s in kernel["steps"] if "pytest_shards.py list" in str(s.get("run", "")))
    assert '--shard "$SHARD" --of "$SHARDS"' in run
    assert re.search(r'^\s*pytest -q -p no:cacheprovider "\$\{files\[@\]\}" --junitxml=', run, re.M)
    assert "xdist" not in WORKFLOW.read_text(encoding="utf-8") and not re.search(r"\s-n\s+(auto|\d)", run)
    names = [s.get("name", "") for s in kernel["steps"]]
    assert "Tests must not dirty the working tree" in names
    env = kernel["env"]
    assert env["PYTHONDONTWRITEBYTECODE"] == "1" and env["AGENTIC_OS_REQUIRE_NODE_TESTS"] == "1"


def test_the_app_suites_and_their_must_not_skip_checks_still_run():
    steps = {s.get("name"): s for s in _jobs()["pytest-apps"]["steps"]}
    for name in ("The real FastMCP HTTP transport test must run, not skip", "App-level suite (the test files directly under apps/)",
                 "The drill-down contract tests must run, not skip", "Per-app suites", "Tests must not dirty the working tree",
                 "edge-sentinel evaluation metrics (publish the numbers, not just the check)", "Upload the evaluation artifact"):
        assert name in steps, name


def test_the_kernel_results_still_reach_the_dashboard_as_one_file():
    gate = _jobs()["pytest"]
    report = next(s for s in gate["steps"] if s.get("uses") == "./.github/actions/report-qa")
    assert report["with"]["suite"] == "kernel-tests" and report["with"]["junit"].endswith("/kernel-tests.xml")
    merge = next(s for s in gate["steps"] if "merge-junit" in str(s.get("run", "")))
    assert "kernel-tests.xml" in merge["run"] and "pipefail" in merge["run"]
    upload = next(s for s in _jobs()["pytest-kernel"]["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@"))
    assert upload["with"]["if-no-files-found"] == "error"
