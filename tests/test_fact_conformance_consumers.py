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


#: valid figures agentic-os withholds on purpose, with why
KNOWN_OVER_WITHHELD = {
    # the pack confirms two different bindings under one approval reference ("approvals:record-1"); the approvals check accepts an
    # approval reference for exactly one binding, so the second confirmation is not one this app issued
    "positive.confirmed_with_family_document": "one approval reference for two bindings",
}


@needs_decisions
@pytest.mark.parametrize("surface", sorted(fc.SURFACES))
def test_every_surface_shows_the_valid_figures(surface):
    report = fc.run_surface(surface, categories=("positive",))
    failures = {k: v for k, v in report.failures.items() if k not in KNOWN_OVER_WITHHELD}
    assert report.results and not failures, report.summary()


def test_stale_submissions_are_generated_for_the_confirmation_endpoint():
    subs = fc.stale_submissions()
    assert subs and all(s["current"] != s["stale"] for s in subs)


@needs_decisions
def test_the_confirmation_endpoint_refuses_every_stale_submission(tmp_path, monkeypatch):
    """Each pack answer with a decision, served as the current resolution: a decision naming an older resolution version of the fact
    is refused as ``stale`` (409) before anything else about it is looked at."""
    from agentic_os.knowledge import facts
    from tests._desktop_world import DesktopWorld
    from tests.test_contract_facts_consumer import A1, MSA
    facts.forget_readers()
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    w.register(w.folder("contracts", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1}))
    subs = fc.stale_submissions()
    assert subs
    checked = 0
    for s in subs:
        res = fc._resolution(s["response"], s.get("options") or {})
        if res is None or res.context.fact(s["fact_ref"]) is None:
            continue
        monkeypatch.setattr(facts, "resolve", lambda *a, _r=res, **k: _r)
        r = w.post("/api/knowledge/fact-candidate/decision",
                   {"slot": s["fact_ref"], "candidate": "c", "decision": "confirm", "digest": "0" * 64,
                    "fact_ref": s["fact_ref"], "resolution_version": s["stale"]})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "stale", (s["case"], r.status_code, r.text[:200])
        checked += 1
    assert checked, "no pack answer could be served as the current resolution"
