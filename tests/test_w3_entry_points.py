"""W3: Sidekick, direct API calls, scheduled workflows, webhook-triggered workflows, MCP tools, local and background agents and mission nodes pass through THE SAME boundary for a
public post. The same action is driven through each; the decision, the card, the receipt and the boundary's audit are the same. FIXTURE-TESTED (simulators).
"""
from __future__ import annotations

import json

import pytest

from agentic_os.integration.w3 import publishing_operator
from tests.outbound_world import GRANTS, T
from tests.test_outbound_entry_points import ENTRY_POINTS, SUBJECT, Driver, _strip_card, audit_shape, norm
from tests.w3_world import W3World


class W3Driver(Driver):
    def __init__(self, ep, w):
        super().__init__(ep, w)
        GRANTS[self.subject] = {"social.publish"}

    def call(self, cap, args):
        if self.ep == "mission":
            out = publishing_operator(self.caller, T, self.subject).invoke(cap, dict(args), str(args["idempotency_key"]))
            st = out.get("status")
            return {"pending_approval": "pending_approval", "ok": "ok", "error": "error"}[st], {k: v for k, v in out.items() if k != "status"} or None
        return super().call(cap, args)


@pytest.fixture
def worlds(tmp_path):
    return {ep: W3World(tmp_path / ep) for ep in ENTRY_POINTS}


def posts(w):
    return len(w.postiz.posts())


def run_approval_path(ep, w):
    d = W3Driver(ep, w)
    a = w.pargs("schedule")
    s1, o1 = d.call("social.post.schedule", a)
    row = w.approvals.get(T, w.eid(a))
    waiting = {"posts": posts(w), "approval": row["status"], "card": _strip_card(json.loads(row["card"])), "digest": row["digest"]}
    w.approve(a)
    s2, o2 = d.call("social.post.schedule", a)
    s3, o3 = d.call("social.post.schedule", a)                                 # the same key again: a replay, not a second post
    return {"first": (s1, o1), "waiting": waiting, "second": (s2, norm(o2)), "third": (s3, norm(o3)), "posts": posts(w), "uploads": len(w.postiz.uploads()),
            "receipt": norm(w.receipt(a)), "audit": audit_shape(w, w.eid(a))}


def test_the_same_approval_path_gives_the_same_decision_card_receipt_and_audit_through_every_entry_point(worlds):
    results = {ep: run_approval_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["first"][0] == "pending_approval" and base["waiting"]["posts"] == 0 and base["waiting"]["approval"] == "pending"
    assert base["second"][0] == "ok" and base["second"][1]["state"] == "sent" and base["posts"] == 1 and base["uploads"] == 1
    for ep, got in results.items():
        assert json.loads(json.dumps(got, sort_keys=True, default=str)) == json.loads(json.dumps(base, sort_keys=True, default=str)), f"{ep} differs from rest"
    for ep, w in worlds.items():
        rows = w.approvals.audit_rows(T, w.eid(w.pargs("schedule")))
        assert {r["entry_point"] for r in rows if r["phase"] in ("proposed", "call", "result")} == {"rest" if ep in ("rest", "local_agent", "background_agent") else ep}


def run_label_path(ep, w):
    d = W3Driver(ep, w)
    a = w.pargs("schedule", asset=w.asset("unlabelled", ai=True, label="none"))
    s, o = d.call("social.post.schedule", a)
    return {"call": (s, norm(o)), "pending": len(w.approvals.pending(T)), "posts": posts(w), "uploads": len(w.postiz.uploads())}


def test_an_ai_file_without_its_label_is_refused_the_same_way_through_every_entry_point(worlds):
    results = {ep: run_label_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["call"][1]["state"] == "refused" and base["call"][1]["code"] == "ai_label_missing" and base["pending"] == 0 and base["posts"] == 0
    for ep, got in results.items():
        assert got == base, ep


def run_bytes_path(ep, w):
    d = W3Driver(ep, w)
    a = w.pargs("schedule")
    d.call("social.post.schedule", a)
    w.approve(a)
    info, data = w.assets._files[(T, a["asset"]["asset_id"])]
    w.assets.replace_bytes(T, a["asset"]["asset_id"], data[:-1] + bytes([data[-1] ^ 1]))
    s, o = d.call("social.post.schedule", a)
    return {"call": (s, norm(o)), "posts": posts(w), "uploads": len(w.postiz.uploads()), "approval": w.approvals.get(T, w.eid(a))["status"]}


def test_one_changed_byte_is_refused_the_same_way_through_every_entry_point(worlds):
    results = {ep: run_bytes_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["call"][1]["code"] == "asset_changed" and base["posts"] == 0 and base["uploads"] == 0 and base["approval"] == "approved"
    for ep, got in results.items():
        assert got == base, ep


def run_kill_path(ep, w):
    d = W3Driver(ep, w)
    a = w.pargs("schedule")
    d.call("social.post.schedule", a)
    w.approve(a)
    w.boundary.kill(T, actor="person:owner", reason="stop")
    s, o = d.call("social.post.schedule", a)
    return {"call": (s, norm(o)), "posts": posts(w), "uploads": len(w.postiz.uploads())}


def test_the_kill_switch_stops_a_post_the_same_way_through_every_entry_point(worlds):
    results = {ep: run_kill_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["call"][1]["code"] == "halted" and base["posts"] == 0
    for ep, got in results.items():
        assert got == base, ep


def run_dm_path(ep, w):
    d = W3Driver(ep, w)
    a = dict(w.pargs("schedule"), recipient="someone@example.invalid")
    s, o = d.call("social.post.schedule", a)
    return {"status": s, "pending": len(w.approvals.pending(T)), "posts": posts(w)}


def test_a_publishing_call_that_names_a_person_is_refused_the_same_way_through_every_entry_point(worlds):
    results = {ep: run_dm_path(ep, w) for ep, w in worlds.items()}
    base = results["rest"]
    assert base["status"] in ("error", "denied") and base["pending"] == 0 and base["posts"] == 0
    for ep, got in results.items():
        assert got == base, ep


@pytest.mark.parametrize("ep", ENTRY_POINTS)
def test_an_entry_point_whose_principal_lacks_the_publish_permission_cannot_run_the_capability(tmp_path, ep):
    w = W3World(tmp_path / "w")
    d = W3Driver(ep, w)
    GRANTS[SUBJECT[ep]] = set()
    s, o = d.call("social.post.schedule", w.pargs("schedule"))
    assert s in ("denied", "error") and posts(w) == 0 and w.approvals.pending(T) == []
