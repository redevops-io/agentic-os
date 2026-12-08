"""The shared fact-resolution conformance pack through agentic-os's consumer surfaces (runner: tests/_fact_conformance_consumers.py).

The pack is vendored from runtime-contracts (tests/fact_conformance) and checked against its manifest. The surface tests need
the decision contract (runtime_contracts.graph.decision, runtime-contracts after v0.3.19) and skip with that reason until the
pin moves. Safety is the gate: no surface shows as current a figure the pack withholds, and the valid figures are shown.
"""
from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

from tests import _fact_conformance_consumers as fc
from tests.fact_conformance import runner

PACK = pathlib.Path(runner.__file__).parent
needs_decisions = pytest.mark.skipif(not fc.has_decisions(),
                                     reason="runtime-contracts without runtime_contracts.graph.decision (pin after v0.3.19)")


def test_the_vendored_pack_matches_its_manifest():
    m = json.loads((PACK / "MANIFEST.json").read_text(encoding="utf-8"))
    changed = [n for n, h in m["files"].items() if hashlib.sha256((PACK / n).read_bytes()).hexdigest() != h]
    assert changed == [], f"re-export the pack from runtime-contracts (python -m golden.conformance.export): {changed}"


@needs_decisions
@pytest.mark.parametrize("surface", sorted(fc.SURFACES))
def test_no_surface_shows_a_figure_the_pack_withholds(surface):
    report = fc.run_surface(surface)
    unsafe = {k: v for k, v in report.failures.items() if any("shown as current" in x or "shows" in x for x in v)}
    assert not unsafe, runner.Report(unsafe).summary()


@needs_decisions
@pytest.mark.parametrize("surface", sorted(fc.SURFACES))
def test_every_surface_shows_the_valid_figures(surface):
    report = fc.run_surface(surface, categories=("positive",))
    assert report.results and not report.failures, report.summary()


def test_stale_submissions_are_generated_for_the_confirmation_endpoint():
    subs = fc.stale_submissions()
    assert subs and all(s["current"] != s["stale"] for s in subs)
