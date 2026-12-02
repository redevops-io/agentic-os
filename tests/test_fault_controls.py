"""packaging/acceptance/fault_controls.py: every control names the gate meant to catch it, the defect, and the exact text it changes in the source tree (so that a refactor that
removes the text makes the control fail loudly instead of passing without a defect)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("fault_controls", REPO / "packaging" / "acceptance" / "fault_controls.py")
fc = importlib.util.module_from_spec(spec)
sys.modules["fault_controls"] = fc
spec.loader.exec_module(fc)


def test_every_control_names_a_gate_a_defect_and_the_text_it_changes():
    ids = [c["id"] for c in fc.CONTROLS]
    assert len(ids) == len(set(ids)) and len(ids) >= 6
    for c in fc.CONTROLS:
        assert c["gate"] and c["run"][0].endswith((".py",)) and (REPO / "packaging" / "acceptance" / c["run"][0]).is_file()
        if c["defect"] is None:
            assert not c.get("edit") and c["expect_fail"] == []
            continue
        rel, old, new = c["edit"]
        text = (REPO / rel).read_text(encoding="utf-8")
        assert text.count(old) == 1 and new != old, c["id"]            # the defect is found exactly once in the shipped source
        assert c["expect_fail"] and (c.get("known_gap") or c["expect_fail"][0])
    script = lambda c: c["run"][0]      # noqa: E731
    baselines = [c for c in fc.CONTROLS if c["defect"] is None]
    assert {script(c) for c in baselines} >= {script(c) for c in fc.CONTROLS if c["defect"] is not None}      # each gate has a baseline that must pass


def test_a_control_that_is_not_detected_is_a_failure_unless_it_is_a_recorded_gap():
    gaps = [c["id"] for c in fc.CONTROLS if c.get("known_gap")]
    assert gaps == ["category-of-consent-ignored"]
