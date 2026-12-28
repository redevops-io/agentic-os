"""The deleted-ledger cases of the damaged-store gate (packaging/acceptance/damaged_store.py): ``writes/events.jsonl`` deleted with its checkpoint kept, and with its
checkpoint deleted too. Real starts of the packaged entry on a profile the service makes through its own routes, for the checkout (each row passes: it refuses to
start, names the file, changes nothing, and the same request waits once the file is put back) and for the same entry with the start check switched off
(tests/_unchecked_entry.py, what a build that starts over a deleted ledger does: the gate fails it). If the gate could not tell the two apart it would prove nothing.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("damaged_store_gate", REPO / "packaging" / "acceptance" / "damaged_store.py")
ds = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ds)

KEPT, BOTH = "the ledger is missing and its checkpoint is kept", "the ledger and its checkpoint are both missing"
CASES = [c for c in ds.CASES if c[0] in (KEPT, BOTH)]
CHECKOUT = [sys.executable, str(REPO / "packaging" / "sidecar_main.py")]
UNCHECKED = [sys.executable, str(REPO / "tests" / "_unchecked_entry.py")]
ROWS = [f"{name}: {prop}" for name in (KEPT, BOTH) for prop in ds.PROPERTIES] + [f"{name}: the same request waits again once the cause is undone" for name in (KEPT, BOTH)]


def rows_of(sidecar) -> dict:
    ds.RESULTS.clear()
    ds.run(sidecar, CASES)
    return {r["check"]: r for r in ds.RESULTS}


@pytest.fixture(scope="module")
def correct_build():
    return rows_of(CHECKOUT)


@pytest.fixture(scope="module")
def build_that_starts_over_it():
    return rows_of(UNCHECKED)


def test_both_cases_are_in_the_gate_script():
    assert len(CASES) == 2 and all(rel == "writes/events.jsonl" and undo for _, rel, _, undo in CASES)


@pytest.mark.parametrize("row", ROWS)
def test_a_build_that_refuses_to_start_over_a_deleted_ledger_passes_every_row(correct_build, row):
    assert correct_build[row]["status"] == "pass", correct_build[row]
    assert correct_build["control: an untouched copy of the profile starts and shows the same request waiting"]["status"] == "pass"


@pytest.mark.parametrize("case", [KEPT, BOTH])
def test_a_build_that_starts_over_a_deleted_ledger_fails_the_gate(build_that_starts_over_it, case):
    rows = build_that_starts_over_it
    assert rows["control: an untouched copy of the profile starts and shows the same request waiting"]["status"] == "pass", "the same build is fine on a healthy profile"
    assert rows[f"{case}: ends by itself with the launcher's error record and starts nothing"]["status"] == "fail", rows
    assert rows[f"{case}: explains it in words, names the file, and prints no crash trace"]["status"] == "fail", rows


def test_the_damage_removes_the_files_and_puts_back_the_same_bytes(tmp_path):
    ledger = tmp_path / "events.jsonl"
    ledger.write_bytes(b'{"seq": 1}\n')
    (tmp_path / "events.jsonl.anchor").write_bytes(b"checkpoint")
    with ds.ledger_missing(str(ledger)):
        assert not ledger.exists() and (tmp_path / "events.jsonl.anchor").exists()
    assert ledger.read_bytes() == b'{"seq": 1}\n'
    with ds.ledger_and_checkpoint_missing(str(ledger)):
        assert not ledger.exists() and not (tmp_path / "events.jsonl.anchor").exists()
    assert ledger.read_bytes() == b'{"seq": 1}\n' and (tmp_path / "events.jsonl.anchor").read_bytes() == b"checkpoint"


def test_a_profile_without_the_checkpoint_is_an_error_not_a_pass(tmp_path):
    """The case with both files deleted proves nothing when there was no checkpoint to delete: it says so instead of running."""
    ledger = tmp_path / "events.jsonl"
    ledger.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="would prove nothing"):
        with ds.ledger_and_checkpoint_missing(str(ledger)):
            pass
    assert ledger.read_bytes() == b"x" and sorted(os.listdir(tmp_path)) == ["events.jsonl"]
