"""W3 reliability: across PROCESS RESTARTS (a real SIGKILL at points of the outbox), an unknown outcome is never posted again, a duplicate is never posted, and a person alone releases an
effect a reconcile found absent. FIXTURE-TESTED: the Postiz is a SQLite simulator whose state outlives any one process; nothing is posted anywhere.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

pytest.importorskip("httpx", reason="the Postiz simulator is driven over httpx.MockTransport; the native core lane installs no web stack")

from agentic_os.agent_gateway.contracts import GatewayStatus
from tests.outbound_world import T
from tests.w3_world import PNG, W3World

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable


def child(root, task, path, *extra, expect_death=False):
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p), "HOME": os.environ.get("HOME", ""), "LANG": "en_US.UTF-8"}
    p = subprocess.run([PY, "-m", "tests.w3_child", str(root), task, str(path), *extra], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    if expect_death:
        assert p.returncode == -9, f"expected SIGKILL, got {p.returncode}: {p.stderr[-600:]}"
        return None
    assert p.returncode == 0, p.stderr[-800:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def reopen(w: W3World) -> W3World:
    w2 = W3World(w.root, fresh=False, assets=w.assets)
    return w2


def n_posts(w):
    return len(w.postiz.posts())


# ═══ a process killed at any point ══════════════════════════════════════════════════════════════════════
#            point             posts at Postiz after the kill
CRASHES = [("claimed", 0), ("dispatched", 0), ("returned", 1)]


@pytest.mark.parametrize("point,posted", CRASHES, ids=[c[0] for c in CRASHES])
def test_a_process_killed_at_any_point_never_posts_twice_and_waits_for_a_person_when_nothing_was_posted(tmp_path, point, posted):
    w = W3World(tmp_path / "w")
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    path = tmp_path / "args.json"
    path.write_text(json.dumps(a))
    child(w.root, "schedule", path, "die_at", point, expect_death=True)

    w2 = reopen(w)
    assert w2.row(a)["state"] == "unknown_outcome" and n_posts(w2) == posted          # claimed before the call: whatever happened next, nothing resends it
    for _ in range(2):                                                                # a retry by a client, a scheduler or a restart: nothing is posted
        r = w2.publish("schedule", a, protocol="restart")
        assert r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:") and n_posts(w2) == posted
    rc = w2.boundary.reconcile(T, w2.eid(a))                                           # the reconcile asks Postiz's calendar, once, and records what it said
    if posted:
        assert rc["state"] == "confirmed" and rc["provider_ref"].startswith("post_")
        again = w2.publish("schedule", a)
        assert again.output["state"] == "confirmed" and n_posts(w2) == 1               # asking after the fact returns the receipt and posts nothing
    else:
        assert rc["state"] == "failed" and rc["code"] == "absent_at_reconcile" and n_posts(w2) == 0
        assert w2.publish("schedule", a).status is GatewayStatus.ERROR and n_posts(w2) == 0          # still no retry on its own: only a person releases it
        assert w2.boundary.release_for_retry(T, w2.eid(a), actor="person:owner", reason="Postiz has no trace of it")
        r = w2.publish("schedule", a)
        assert r.output["state"] == "sent" and n_posts(w2) == 1                       # one approval, one post, after the person's release
        assert w2.publish("schedule", a).output["state"] == "sent" and n_posts(w2) == 1


# ═══ unknown outcomes without a crash ═══════════════════════════════════════════════════════════════════
def test_a_timeout_after_postiz_accepted_the_post_is_never_posted_again_across_restarts(tmp_path):
    w = W3World(tmp_path / "w")
    w.postiz.arm_fault("timeout_after_accept")
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    r = w.publish("schedule", a)
    assert r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:") and n_posts(w) == 1       # Postiz has it; the caller was not told
    for _ in range(3):
        assert w.publish("schedule", a).status is GatewayStatus.ERROR
    w2 = reopen(w)
    assert w2.publish("schedule", a).status is GatewayStatus.ERROR and n_posts(w2) == 1
    rc = w2.boundary.reconcile(T, w2.eid(a))
    assert rc["state"] == "confirmed" and n_posts(w2) == 1 and len(w2.postiz.uploads()) == 1


def test_a_timeout_that_stored_nothing_is_found_absent_and_a_person_releases_it_for_one_more_try(tmp_path):
    w = W3World(tmp_path / "w")
    w.postiz.arm_fault("timeout_lost")
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    assert w.publish("schedule", a).error.startswith("outcome_unknown:") and n_posts(w) == 0
    assert w.boundary.reconcile(T, w.eid(a))["code"] == "absent_at_reconcile"
    assert w.publish("schedule", a).status is GatewayStatus.ERROR and n_posts(w) == 0
    assert w.boundary.release_for_retry(T, w.eid(a), actor="person:owner", reason="absent at Postiz")
    assert w.publish("schedule", a).output["state"] == "sent" and n_posts(w) == 1


def test_a_calendar_that_cannot_be_read_leaves_the_outcome_unknown_and_nothing_is_resent(tmp_path):
    w = W3World(tmp_path / "w")
    w.postiz.arm_fault("timeout_after_accept")
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    w.publish("schedule", a)
    w.postiz.revoke_credential("sim-key-pub")                                         # the lookup cannot be made
    rc = w.boundary.reconcile(T, w.eid(a))
    assert rc["state"] == "unknown_outcome" and n_posts(w) == 1
    assert w.publish("schedule", a).status is GatewayStatus.ERROR and n_posts(w) == 1


def test_a_postiz_that_does_not_name_the_post_is_read_back_to_the_one_new_entry_that_is_it(tmp_path):
    w = W3World(tmp_path / "w")
    w.postiz.arm_fault("unnamed")
    a = w.pargs("schedule")
    r = w.run_to_end("schedule", a)
    (post,) = w.postiz.posts()
    assert r.output["state"] == "sent" and r.output["provider_ref"] == post["id"]


def test_a_refusal_by_postiz_is_definite_so_nothing_is_unknown_and_nothing_stays_half_done(tmp_path):
    w = W3World(tmp_path / "w")
    w.postiz.arm_fault("reject")
    a = w.pargs("schedule")
    r = w.run_to_end("schedule", a)
    assert r.output["state"] == "failed" and r.output["code"] == "rejected" and n_posts(w) == 0
    assert w.publish("schedule", a).output["code"] == "rejected" and n_posts(w) == 0


def test_concurrent_callers_of_one_approved_post_make_one_post(tmp_path):
    import threading
    w = W3World(tmp_path / "w")
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    out = []

    def go():
        out.append(w.publish("schedule", a))
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert n_posts(w) == 1 and len(w.postiz.uploads()) == 1
    assert all(r.status in (GatewayStatus.OK, GatewayStatus.ERROR) for r in out)


def test_a_file_changed_after_a_crash_cannot_be_posted_under_the_old_approval(tmp_path):
    w = W3World(tmp_path / "w")
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    w2 = reopen(w)
    w2.assets.replace_bytes(T, a["asset"]["asset_id"], PNG + b"!")
    r = w2.publish("schedule", a)
    assert r.output["code"] == "asset_changed" and n_posts(w2) == 0
