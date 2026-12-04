"""The owner's explicit undo authorization, and the reservation of an undo that was never sent.

A revoked authority stays revoked, whatever is issued after it. The one other thing that can allow an undo is a separate, expiring,
revocable authorization an owner issues for this mission's applied effects: it allows those undos and nothing else, and it is
reserved in the same ledger. An undo that was not sent returns its reservation, and a refusal does not use up a retry."""
from __future__ import annotations

import time

import pytest

from agentic_os.evidence_query.authz import StaticCeiling
from agentic_os.mission.authority import Action, AuthorityEnvelope, AutonomyBudget, Grant
from agentic_os.mission.runtime import CompensationNotAuthorized
from agentic_os.mission.types import MissionState
from tests._principals import authn
from tests.test_compensation_dispatch import KEY, WITH_UNDO, NotApplied, World, production  # noqa: F401 (production: autouse profile)

OWNER = StaticCeiling({"mission.acme.authorize_undo"})


def owner(**kw):
    return authn("owner", tenant="acme", **kw)


def issue(w, **kw):
    return w.rt.authorize_undo(w.m.id, principal=owner(), ceiling=OWNER, reason="the customer asked for the change to be reversed", **kw)


def revoked_world(tmp_path, grants=WITH_UNDO):
    w = World(tmp_path, grants=grants, revoke_on_failure=True)
    w.run()
    assert w.undone == [] and [d["rule"] for d in w.events("CompensationDenied")] == ["revoked"]
    return w


# ── a revocation is not lifted ──────────────────────────────────────────────────────────────────────────────────────
def test_a_newer_authority_version_does_not_lift_a_revocation(tmp_path):
    w = revoked_world(tmp_path)
    w.envelope(WITH_UNDO)                                                    # the owner puts a newer version of the same authority
    w.retry()
    assert w.undone == [] and w.lease(1) is None
    assert w.envelopes.is_revoked(KEY)


def test_an_undo_authorization_lets_the_applied_effect_be_undone_and_leaves_the_revocation_in_place(tmp_path):
    w = revoked_world(tmp_path)
    rec = issue(w)
    assert rec["key"] == f"undo:{w.m.id}:1" and rec["node_ids"] == [w.node.id] and rec["capabilities"] == ["res.a"]
    w.retry()
    assert w.undone == ["a"] and w.events("CompensationAuthorized")[-1]["authority_basis"] == f"undo_authorization:{rec['key']}"
    assert w.lease(1)["state"] == "settled" and w.lease(1)["key"] == rec["key"]          # reserved in the same ledger, under its own key
    assert w.envelopes.is_revoked(KEY)                                       # the mission's own authority is still revoked
    assert w.events("UndoAuthorizationIssued")[0]["issuer"]["id"] == "owner"


def test_an_undo_authorization_allows_no_forward_action_and_no_other_undo(tmp_path):
    w = revoked_world(tmp_path)
    rec = issue(w)
    now = time.time()
    forward = Action(capability="res.a", arguments={}, risk_tier=1, side_effecting=True)
    assert not w.guard.check(rec["key"], "acme", forward).allowed
    assert not w.guard.check(KEY, "acme", forward).allowed                    # nor does it reopen the mission's own authority
    assert not w.guard.check_compensation(rec["key"], "acme", "crm.finish").allowed
    env = w.envelopes.get(rec["key"])
    assert [g.capability for g in env.grants] == ["compensate:res.a"] and 0 < env.expires_at - now <= 3601


def test_an_undo_authorization_expires_and_can_be_revoked(tmp_path):
    w = revoked_world(tmp_path)
    issue(w)
    revoked = w.rt.revoke_undo_authorization(w.m.id, principal=owner(), ceiling=OWNER, reason="the request was withdrawn")
    assert revoked["key"] == f"undo:{w.m.id}:1" and w.events("UndoAuthorizationRevoked")
    w.retry()
    assert w.undone == [] and w.lease(1) is None
    rec = issue(w, ttl_s=0.2)                                                # a new authorization is a new key, not a lifted revocation
    assert rec["key"] == f"undo:{w.m.id}:2"
    time.sleep(0.4)
    w.retry()
    assert w.undone == [] and w.lease(1) is None
    assert w.guard.check_compensation(rec["key"], "acme", "res.a").rule == "expired"


@pytest.mark.parametrize("who,ceiling,why", [
    (authn("owner", tenant="acme", kind="service"), OWNER, "not_a_person"),
    (authn("someone", tenant="acme"), StaticCeiling({"mission.acme.compensate"}), "not_authorized"),
    (authn("owner", tenant="acme"), None, "not_authorized")])
def test_only_a_person_with_the_owner_permission_can_issue_one(tmp_path, who, ceiling, why):
    w = revoked_world(tmp_path)
    with pytest.raises(CompensationNotAuthorized, match=why):
        w.rt.authorize_undo(w.m.id, principal=who, ceiling=ceiling, reason="the customer asked for the change to be reversed")
    assert not w.events("UndoAuthorizationIssued") and [r["reason"] for r in w.events("UndoAuthorizationRefused")] == [why]
    w.retry()
    assert w.undone == []


def test_an_undo_authorization_is_for_this_tenant_and_a_stated_reason(tmp_path):
    w = revoked_world(tmp_path)
    with pytest.raises(Exception):                                           # another tenant's person is refused by the principal check
        w.rt.authorize_undo(w.m.id, principal=authn("owner", tenant="other"), ceiling=OWNER, reason="the customer asked for the change")
    with pytest.raises(ValueError):
        w.rt.authorize_undo(w.m.id, principal=owner(), ceiling=OWNER, reason="x")
    with pytest.raises(ValueError):
        issue(w, ttl_s=90000)
    assert not w.events("UndoAuthorizationIssued")


def test_an_undo_authorization_limits_the_number_of_undos(tmp_path):
    w = revoked_world(tmp_path)
    rec = issue(w)
    assert w.envelopes.get(rec["key"]).grants[0].max_calls == 3              # the attempts one applied effect can have


# ── an undo that was not sent returns its reservation ───────────────────────────────────────────────────────────────
ONE_UNDO = (Grant("*"), Grant("compensate:*", max_calls=1))


def test_an_undo_the_operator_says_changed_nothing_returns_its_reservation(tmp_path):
    w = World(tmp_path, grants=ONE_UNDO, revoke_on_failure=False)
    w.client._handlers["res.undo_a"] = lambda i: (_ for _ in ()).throw(NotApplied("nothing was applied"))
    w.run()
    assert w.lease(1)["state"] == "released"
    w.client._handlers["res.undo_a"] = lambda i: {"undone": True, "executed": True}
    w.retry()                                                                # max_calls=1: the first attempt did not use it up
    assert w.lease(2)["state"] == "settled" and w.m.state is not MissionState.COMPENSATION_FAILED


class Stop(BaseException):
    """The process is gone."""


def stop_at_undo_dispatch(w):
    """The process is gone just before the ledger's DISPATCHED mark of an undo is taken (the forward steps are unaffected)."""
    real = w.guard.dispatch_once

    def hook(lease_id, *a, **k):
        if ":undo:" in lease_id:
            w.guard.__dict__.pop("dispatch_once")
            raise Stop("before the undo was dispatched")
        return real(lease_id, *a, **k)
    w.guard.dispatch_once = hook


@pytest.mark.parametrize("point", ["dispatch_once", "send"])
def test_a_stop_around_the_undo_is_resolved_by_a_retry_without_a_stuck_reservation(tmp_path, point):
    w = World(tmp_path, grants=ONE_UNDO, revoke_on_failure=False)
    if point == "dispatch_once":
        stop_at_undo_dispatch(w)
    else:
        def undo(_):
            w.client._handlers["res.undo_a"] = lambda i: (w.undone.append("a"), {"undone": True, "executed": True})[1]
            w.undone.append("a")
            raise Stop("after the undo was sent")
        w.client._handlers["res.undo_a"] = undo
    m = w.rt.create_mission("go", policy_refs=["*"], failure_policy="COMPENSATE_DECLARED", tenant="acme")
    w.m = m
    with pytest.raises(Stop):
        w.rt.run(m.id)
    w.node = next(n for n in w.rt._plans[m.id].graph.nodes if n.capability == "res.a")
    state = {"dispatch_once": "reserved", "send": "dispatched"}[point]
    assert w.lease(1)["state"] == state
    w.rt.run(m.id)                                                           # the next run records what the log and the ledger show
    if point == "dispatch_once":
        assert w.lease(1)["state"] == "released" and w.undone == []         # never sent: the reservation is back, a retry is allowed
        assert any("not_sent" in e["reason"] for e in w.events("CompensationFailed"))
        w.retry()
        assert w.undone == ["a"] and w.lease(2)["state"] == "settled"
    else:
        assert w.lease(1)["state"] == "unknown" and w.events("CompensationFailed")[-1]["uncertain"] is True
        w.rt.run(m.id)
        assert w.undone == ["a"]                                             # not sent again on its own
        w.retry()                                                            # a person says it did not happen: that attempt's reservation is returned
        assert w.lease(1)["state"] == "released" and w.undone == ["a", "a"] and w.lease(2)["state"] == "settled"
        assert w.events("CompensationRetryRequested")[-1]["released_reservations"] == [w.lease(1)["lease_id"]]


# ── a refusal is not an attempt ─────────────────────────────────────────────────────────────────────────────────────
def test_a_refused_undo_does_not_use_up_the_attempts_a_person_can_retry_with(tmp_path):
    w = World(tmp_path, grants=(Grant("*"), Grant("compensate:*", max_calls=0)))
    w.run()
    for _ in range(4):
        w.retry()
    assert w.undone == [] and {d["rule"] for d in w.events("CompensationDenied")} == {"grant_limit"}
    w.envelope((Grant("*"), Grant("compensate:*")))                          # the owner extends the limit
    w.retry()
    assert w.undone == ["a"] and w.lease(1)["state"] == "settled"
    assert w.m.state is not MissionState.COMPENSATION_FAILED
