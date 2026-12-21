"""A human's approval is bound to the inputs they were shown (audit F1): inputs changed between park and
resume invalidate the approval and park the node again instead of running."""
from __future__ import annotations

import pytest

import fastapi  # noqa: F401  (required test dependency: absent must FAIL, never skip)
from agentic_os.app_kit.mission_launcher import MissionRuntimeLauncher  # noqa: E402
from agentic_os.mission.types import MissionState  # noqa: E402
from tests import test_mission_inputs_delivery_and_explicit_planning as base  # noqa: E402
from tests._grants import registry_grants

_op, _rt, _req, seen = base._op, base._rt, base._req, base.seen


def _park(rt, req):
    mid = MissionRuntimeLauncher(rt, policy_refs=registry_grants(rt)).launch(req)
    rt.run(mid)
    assert rt._missions[mid].state is MissionState.WAITING_HUMAN
    return mid


def _events(rt, mid, typ):
    return [e for e in rt.store.for_mission(mid) if e.type == typ]


def test_the_parked_packet_carries_a_digest_and_the_facts_the_approver_needs():
    rt = _rt(_op())
    mid = _park(rt, _req(inputs={"account_id": "A1", "amount": 100, "currency": "USD", "to": "jane.doe@acme.com"}))
    parked = _events(rt, mid, "NodeParked")[-1].payload
    assert len(parked["inputs_sha256"]) == 64
    assert parked["action_summary"]["amount"] == 100 and parked["action_summary"]["currency"] == "USD"
    assert "jane.doe@acme.com" not in str(parked)                    # emails are masked in the ledger
    task = parked["human_task"]["evidence"]
    assert any(x.startswith("action=") and "amount=100" in x for x in task)


def test_approval_records_the_digest_the_human_was_shown():
    rt = _rt(_op())
    mid = _park(rt, _req(inputs={"account_id": "A1", "amount": 100}))
    shown = _events(rt, mid, "NodeParked")[-1].payload["inputs_sha256"]
    rt.approve(mid, rt.repo.pending_human(mid)["node_id"], "approve")
    assert _events(rt, mid, "ApprovalGranted")[-1].payload["inputs_sha256"] == shown
    assert rt._missions[mid].state is MissionState.SUCCEEDED         # unchanged inputs run as before


def test_inputs_changed_between_park_and_approve_do_not_run_and_park_again():
    rt = _rt(_op())
    mid = _park(rt, _req(inputs={"account_id": "A1", "amount": 100}))
    rt._missions[mid].inputs["amount"] = 1000                        # tampered after the human's review was prepared
    rt.approve(mid, rt.repo.pending_human(mid)["node_id"], "approve")
    assert seen == []                                                # the handler never ran with $1000
    assert _events(rt, mid, "ApprovalInvalidated")[-1].payload["reason"] == "inputs changed since approval"
    assert rt._missions[mid].state is MissionState.WAITING_HUMAN     # waiting for a NEW decision
    new = _events(rt, mid, "NodeParked")[-1].payload
    assert new["action_summary"]["amount"] == 1000                   # the second review shows the real amount
    rt.approve(mid, rt.repo.pending_human(mid)["node_id"], "approve")
    assert seen and seen[-1][1]["amount"] == 1000                    # runs only after a fresh approval


def test_legacy_approvals_without_a_digest_require_a_fresh_decision():
    rt = _rt(_op())
    mid = _park(rt, _req())
    node = rt.repo.pending_human(mid)["node_id"]
    # A pre-digest decision remains in history but cannot authorize another dispatch.
    rt.store.append("ApprovalGranted", mid, {"node_id": node, "edit": None,
                                             "capability": rt._capability_of(mid, node)})
    rt.store.append("NodeResumed", mid, {"node_id": node})
    rt.run(mid)
    assert rt._missions[mid].state is MissionState.WAITING_HUMAN
    assert not seen and _events(rt, mid, "ApprovalInvalidated")


@pytest.mark.parametrize("field,old,new", [
    ("amount", 100, 1000),
    ("currency", "USD", "EUR"),
    ("to", "jane@acme.com", "attacker@evil.com"),                 # recipient
    ("destination", "acct-111", "acct-999"),                      # payout destination
    ("account_id", "A1", "A2"),
    ("invoice_ids", ["i1"], ["i1", "i2"]),                        # a non-summary field still changes the digest
])
def test_changing_any_consequential_field_invalidates_the_approval(field, old, new):
    inputs = {"account_id": "A1", "amount": 100, "currency": "USD", "to": "jane@acme.com",
              "destination": "acct-111", "invoice_ids": ["i1"]}
    assert inputs[field] == old
    rt = _rt(_op())
    mid = _park(rt, _req(inputs=dict(inputs)))
    rt._missions[mid].inputs[field] = new
    rt.approve(mid, rt.repo.pending_human(mid)["node_id"], "approve")
    assert seen == [] and rt._missions[mid].state is MissionState.WAITING_HUMAN
    assert _events(rt, mid, "ApprovalInvalidated")


@pytest.mark.parametrize("field", ["tenant", "operator", "resource"])
def test_review_does_not_transfer_to_another_destination(field):
    rt = _rt(_op())
    mid = _park(rt, _req(inputs={"amount": 100}))
    node_id = rt.repo.pending_human(mid)["node_id"]
    node = next(n for n in rt._plans[mid].graph.nodes if n.id == node_id)
    setattr(rt._missions[mid] if field == "tenant" else node, field, "different")
    rt.approve(mid, node_id, "approve")
    assert not seen and _events(rt, mid, "ApprovalInvalidated")
    assert rt._missions[mid].state is MissionState.WAITING_HUMAN


def test_mutation_at_admission_requires_fresh_decision(monkeypatch):
    rt = _rt(_op())
    mid = _park(rt, _req(inputs={"amount": 100}))
    def mutate(m, plan, node):
        m.inputs["amount"] = 101
        return True
    monkeypatch.setattr(rt, "_pre_exec_ok", mutate)
    rt.approve(mid, rt.repo.pending_human(mid)["node_id"], "approve")
    assert not seen and rt._missions[mid].state is MissionState.WAITING_HUMAN
    assert _events(rt, mid, "NodeParked")[-1].payload["action_summary"]["amount"] == 101


def test_expiry_during_reservation_requires_a_new_decision(monkeypatch):
    from agentic_os.mission import runtime
    rt = _rt(_op())
    mid = _park(rt, _req(inputs={"amount": 100}))
    reserve = rt._dispatch_reservation

    def delayed(*args):
        result = reserve(*args)
        expiry = _events(rt, mid, "ApprovalGranted")[-1].payload["expires_at"]
        monkeypatch.setattr(runtime, "_wall", lambda: expiry)
        return result

    monkeypatch.setattr(rt, "_dispatch_reservation", delayed)
    rt.approve(mid, rt.repo.pending_human(mid)["node_id"])
    assert not seen and not _events(rt, mid, "NodeDispatched")
    assert _events(rt, mid, "ApprovalInvalidated")
    assert rt._missions[mid].state is MissionState.WAITING_HUMAN


def test_lost_grant_after_gating_does_not_dispatch(monkeypatch):
    rt = _rt(_op())
    mid = _park(rt, _req(inputs={"amount": 100}))
    monkeypatch.setattr(rt, "_is_approved", lambda *_: False)
    rt.approve(mid, rt.repo.pending_human(mid)["node_id"])
    assert not seen and _events(rt, mid, "ApprovalInvalidated")
    assert rt._missions[mid].state is MissionState.WAITING_HUMAN


def test_review_hash_preserves_nested_business_fields():
    rt = _rt(_op())
    assert rt._review_digest({"data": {"approval_target": "A"}}) != rt._review_digest(
        {"data": {"approval_target": "B"}})
