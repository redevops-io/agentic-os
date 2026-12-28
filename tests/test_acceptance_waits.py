"""packaging/acceptance/waits.mjs: the acceptance scripts' waits. The property the checks rest on: ``settled`` cannot return before the page
has been quiet for the whole window (so "no console error", "no failed request" and "no second write" are watched at least as long as the
fixed pauses it replaced), and every wait that gives up says what it waited for. Run with node against a stand-in page."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ACC = REPO / "packaging" / "acceptance"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE and os.environ.get("AGENTIC_OS_REQUIRE_NODE_TESTS") != "1", reason="node is not installed")

HARNESS = """
import { waitFor, watch, settled, exited } from %s;
import { EventEmitter } from 'node:events';
const page = new EventEmitter(); let doc = 'a';
page.evaluate = async () => doc;
const req = (url) => ({ url: () => url });
const out = {};
const timed = async (fn) => { const t = Date.now(); try { await fn(); return { ms: Date.now() - t }; } catch (e) { return { ms: Date.now() - t, error: String(e.message) }; } };
watch(page);
out.quiet = await timed(() => settled(page, 'a quiet page', { quietMs: 300 }));
setTimeout(() => { doc = 'b'; }, 200);
out.changed = await timed(() => settled(page, 'a page that changes once', { quietMs: 300 }));
const slow = req('http://x/api/slow');
page.emit('request', slow); setTimeout(() => page.emit('response', { request: () => slow }), 250);
out.inflight = await timed(() => settled(page, 'a request in flight', { quietMs: 300 }));
const late = req('http://x/api/late');
setTimeout(() => { page.emit('request', late); page.emit('requestfailed', late); }, 200);
out.late = await timed(() => settled(page, 'a request that starts late', { quietMs: 300 }));
const stuck = req('http://x/api/stuck'); page.emit('request', stuck);
out.stuck = await timed(() => settled(page, 'a request that never answers', { quietMs: 100, timeoutMs: 600 }));
page.emit('requestfailed', stuck);
let n = 0;
out.value = await waitFor('the third answer', () => (++n === 3 ? 'three' : null), { timeoutMs: 2000, intervalMs: 10 });
out.never = await timed(() => waitFor('a thing that never comes', () => 0, { timeoutMs: 300, intervalMs: 20 }));
out.throws = await timed(() => waitFor('a probe that throws', () => { throw new Error('boom'); }, { timeoutMs: 200, intervalMs: 20 }));
const proc = new EventEmitter(); proc.exitCode = null; proc.signalCode = null;
setTimeout(() => proc.emit('exit', 0), 100);
out.exits = await exited(proc, { timeoutMs: 2000 });
const hung = new EventEmitter(); hung.exitCode = null; hung.signalCode = null;
out.hangs = await exited(hung, { timeoutMs: 100 });
console.log(JSON.stringify(out));
"""


@needs_node
def test_the_waits_hold_their_window_and_say_what_they_waited_for(tmp_path):
    script = tmp_path / "t.mjs"
    script.write_text(HARNESS % json.dumps((ACC / "waits.mjs").as_uri()), encoding="utf-8")
    r = subprocess.run([NODE or "node", str(script)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    o = json.loads(r.stdout.strip().splitlines()[-1])
    assert o["quiet"]["ms"] >= 300 and "error" not in o["quiet"]
    assert o["changed"]["ms"] >= 490 and "error" not in o["changed"], o["changed"]           # the change at 200 ms restarted the window
    assert o["inflight"]["ms"] >= 540 and "error" not in o["inflight"], o["inflight"]         # the window starts when the answer arrives
    assert o["late"]["ms"] >= 490 and "error" not in o["late"], o["late"]
    assert "a request that never answers" in o["stuck"]["error"] and "/api/stuck" in o["stuck"]["error"]
    assert o["value"] == "three"
    assert "timed out after 300 ms waiting for a thing that never comes; last: 0" in o["never"]["error"]
    assert "a probe that throws" in o["throws"]["error"] and "boom" in o["throws"]["error"]
    assert o["exits"] is True and o["hangs"] is False


@needs_node
def test_the_acceptance_scripts_have_no_fixed_pause_outside_a_bounded_poll():
    """A pause that stands for "by now it has happened" may not come back: browser scripts pause only inside waits.mjs and their one
    start-up poll loop. (pending_ui.mjs and demo_isolation_ui.mjs are changed elsewhere and are not held to this here.)"""
    for name in ("ui_workflow.mjs", "context_ui.mjs"):
        lines = (ACC / name).read_text(encoding="utf-8").splitlines()
        bad = [ln.strip()[:120] for ln in lines if ("waitForTimeout" in ln or "sleep(" in ln or "setTimeout(" in ln) and "for (let i = 0;" not in ln]
        assert not bad, (name, bad)
