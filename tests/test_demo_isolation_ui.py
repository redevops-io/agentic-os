"""The Projects UI, in a real browser, on a real installation: no demo or sample content on any screen, in any install state.

Opt-in like the other browser tests: ``RDO_BROWSER_TESTS=1``, ``node`` and Playwright resolvable from ``$PW_ROOT`` (a directory with node_modules), Chromium installed. The sweep itself is
``packaging/acceptance/demo_isolation_ui.mjs`` (every screen, tab and sub-section from the navigation, the Dashboards list, the project switcher, the Sidekick panel with questions, About, and
the page while ``GET /api/projects`` is pending or fails), driven by ``packaging/acceptance/demo_isolation.py --ui``, which also runs it against an installed sidecar in the candidate
acceptance. The negative control is the same sweep on the hosted demo's provider: it MUST find sentinels, or the sweep proves nothing."""
from __future__ import annotations

import os
import tempfile

import pytest

from tests._demo_isolation_support import COMMAND, REPO, di, root, sentinels, state

ok, why = di.ui_available()
pytestmark = pytest.mark.skipif(os.environ.get("RDO_BROWSER_TESTS") != "1" or not ok, reason="browser tests are opt-in: RDO_BROWSER_TESTS=1, node and Playwright in $PW_ROOT (%s)" % why)
OUT = tempfile.mkdtemp(prefix="ui-sweep-", dir=root())


def sweep(name, ins, **kw):
    sent, _, _ = sentinels()
    res = di.ui_sweep(ins.target, sent, name, OUT, **kw)
    assert not res.get("skipped"), "the browser sweep was asked for and did not run: %s" % res.get("skipped")      # opted in: a skipped state is a failure, not a pass
    return res


@pytest.mark.parametrize("name", di.STATES)
def test_no_screen_of_the_ui_shows_demo_content_on_a_real_installation(name):
    res = sweep(name, state(name))
    assert di.ui_state_problems(res) == [], res["problems"][:10]
    assert res["screens"] >= 80 and res["responses"] >= 70           # the navigation, its sub-sections and tabs, the Sidekick questions: not a handful of pages
    assert res["exemptionControl"]["caught"] is True                 # a made-up card on the screen that lists the catalogue is caught: the exemption is only the exact card
    assert res["sampleChipScreens"] == []                            # no Sample chip: this provider serves no fixtures
    assert 'projects: [{"id":"main","sample":false}]' in res["notes"][0]


def test_the_known_ui_findings_are_all_that_the_pinned_ui_shows_and_each_is_still_there():
    res = sweep("empty", state("empty"))
    shown = {(k["screen"], k["hit"]) for k in res["knownUiFindings"]}
    assert shown <= {(k["screen"], k["hit"]) for k in di.KNOWN_UI_FINDINGS}
    assert res["knownUiFindingsGone"] == [], "the UI no longer shows %s: remove it from KNOWN_UI_FINDINGS" % res["knownUiFindingsGone"]


def test_the_sweep_finds_the_demo_on_the_hosted_demos_provider():
    sent, _, _ = sentinels()
    t = di.Target(COMMAND, tempfile.mkdtemp(prefix="ui-hosted-", dir=root()), di.sample_environment(), str(REPO))
    os.makedirs(t.home, exist_ok=True)
    t.start()
    try:
        res = di.ui_sweep(t, sent, "hosted", OUT, expect_sample=True)
    finally:
        t.stop()
    assert di.ui_state_problems(res) == [], res["problems"]
    control = res["negativeControl"]
    assert control["contentScreens"] >= 35 and control["distinctSentinels"] >= 150 and control["scriptedReplies"] >= 3 and control["appNames"] >= 1, control
    assert all(n is not None and n >= 3 for n in control["perScreen"].values()), control["perScreen"]
    assert res["screens"] >= 68 and res["responses"] >= 55
    assert 'projects: [{"id":"customer-ops","sample":true}]' in res["notes"][0]
