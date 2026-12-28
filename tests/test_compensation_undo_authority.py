"""The owner's explicit undo authorization, and the reservation of an undo that was never sent.

A revoked authority stays revoked, whatever is issued after it. The one other thing that can allow an undo is a separate, expiring,
revocable authorization an owner issues for this mission's applied effects: it allows those undos and nothing else, and it is
reserved in the same ledger. An undo that was not sent returns its reservation, and a refusal does not use up a retry."""
from __future__ import annotations

import time

import pytest

from agentic_os.evidence_query.authz import StaticCeiling
from agentic_os.mission.authority import Action, AuthorityEnvelope, AutonomyBudget, Grant
from agentic_os.mission.runtime import ResumeNotAuthorized
from agentic_os.mission.runtime import CompensationNotAuthorized
from agentic_os.mission.types import MissionState
from tests._principals import authn
from tests.test_compensation_dispatch import KEY, WITH_UNDO, NotApplied, World, production  # noqa: F401 (production: autouse profile)
from tests._grants import registry_grants

OWNER = StaticCeiling({"mission.acme.authorize_undo"})


def owner(tenant="acme", **kw):
    return authn("owner", tenant=tenant, **{"method": "projects-sign-in", **kw})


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
    (authn("owner", tenant="acme", kind="service", method="projects-sign-in"), OWNER, "not_a_person"),
    (authn("owner", tenant="acme", method="control-token"), OWNER, "not_a_person"),                                  # a bearer token, even an admin one
    (authn("requester:acme", tenant="acme", roles=("requester",), method="projects-sign-in"), OWNER, "not_a_person"),
    (authn("owner", tenant="acme", method="owner-token"), OWNER, "not_a_person"),
    (authn("owner", tenant="acme"), OWNER, "not_a_person"),                                                         # an unnamed way of signing in
    (authn("someone", tenant="acme", method="projects-sign-in"), StaticCeiling({"mission.acme.compensate"}), "not_authorized"),
    (owner(), None, "not_authorized")])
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
        w.rt.authorize_undo(w.m.id, principal=owner(tenant="other"), ceiling=OWNER, reason="the customer asked for the change")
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
    w = World(tmp_path, grants=(Grant("*"), Grant("compensate:*", max_calls=2 if point == "send" else 1)), revoke_on_failure=False)
    if point == "dispatch_once":
        stop_at_undo_dispatch(w)
    else:
        def undo(_):
            w.client._handlers["res.undo_a"] = lambda i: (w.undone.append("a"), {"undone": True, "executed": True})[1]
            w.undone.append("a")
            raise Stop("after the undo was sent")
        w.client._handlers["res.undo_a"] = undo
    m = w.rt.create_mission("go", policy_refs=registry_grants(w.rt), failure_policy="COMPENSATE_DECLARED", tenant="acme")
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


# ── review of the first version: an interrupted undo can be resolved; the authorization stands in for a lapse only ─────
DENIED = (Grant("*"), Grant("compensate:*", max_calls=0))          # the saga is refused by a full limit: the mission is COMPENSATION_FAILED
ONE_CALL = (Grant("*"), Grant("compensate:*", max_calls=1))


def failed_mission(tmp_path, calls=1):
    w = World(tmp_path, grants=DENIED)
    w.run()
    assert w.m.state is MissionState.COMPENSATION_FAILED and w.lease(1) is None
    w.envelope((Grant("*"), Grant("compensate:*", max_calls=calls)))      # the owner sizes the undo: a call, or room for a retry after an unanswered one
    return w


def interrupted_items(w):
    from agentic_os.mission.compensation_runner import attention_items
    return [i["kind"] for i in attention_items(w.rt, w.m.id)]


def test_a_stop_during_a_persons_retry_before_the_dispatch_is_resolved_by_the_next_retry(tmp_path):
    w = failed_mission(tmp_path)
    stop_at_undo_dispatch(w)
    with pytest.raises(Stop):
        w.retry()
    assert w.lease(1)["state"] == "reserved" and w.undone == []
    assert interrupted_items(w) == ["compensation_interrupted"]    # a person is told
    w.retry()                                                      # the reservation held for an undo that never ran is returned, the call fits
    assert w.undone == ["a"] and w.lease(1)["state"] == "released" and w.lease(2)["state"] == "settled"
    assert w.guard.outstanding(KEY) == [] and interrupted_items(w) == []


def stopping_after_send(w):
    def undo(_):
        w.undone.append("a")
        w.client._handlers["res.undo_a"] = working(w)
        raise Stop("after the undo was sent")
    return undo


def working(w):
    def undo(_):
        w.undone.append("a")
        return {"undone": True, "executed": True}
    return undo


def test_a_stop_during_a_persons_retry_after_the_send_can_be_retried_or_acknowledged(tmp_path):
    for how in ("retry", "acknowledge"):
        (tmp_path / how).mkdir()
        w = failed_mission(tmp_path / how, calls=2)

        w.client._handlers["res.undo_a"] = stopping_after_send(w)
        with pytest.raises(Stop):
            w.retry()
        assert w.lease(1)["state"] == "dispatched" and interrupted_items(w) == ["compensation_interrupted"]
        if how == "acknowledge":
            w.rt.compensation_intervention(w.m.id, "acknowledge", reason="removed by hand", principal=authn("ops", tenant="acme"))
            assert w.undone == ["a"] and w.events("CompensationAcknowledged") and interrupted_items(w) == []
        else:
            w.retry()                                              # the person says it did not happen: the one sized call is available again
            assert w.undone == ["a", "a"] and w.lease(1)["state"] == "released" and w.lease(2)["state"] == "settled"
            assert w.events("CompensationRetryRequested")[-1]["released_reservations"] == [w.lease(1)["lease_id"]]


def test_a_stop_between_the_request_and_its_authorization_is_resolved(tmp_path):
    w = failed_mission(tmp_path)
    real = w.rt.store.append

    def append(type, mission_id, payload):
        if type == "CompensationAuthorized":
            w.rt.store.append = real
            raise Stop("reserved, not yet authorized")
        return real(type, mission_id, payload)
    w.rt.store.append = append
    with pytest.raises(Stop):
        w.retry()
    assert w.lease(1)["state"] == "reserved" and interrupted_items(w) == ["compensation_interrupted"]
    w.retry()
    assert w.undone == ["a"] and w.guard.outstanding(KEY) == []


def test_an_operator_compensate_also_resolves_an_interrupted_undo(tmp_path):
    w = failed_mission(tmp_path)
    stop_at_undo_dispatch(w)
    with pytest.raises(Stop):
        w.retry()
    w.rt.compensate(w.m.id, principal=authn("ops", tenant="acme"), ceiling=StaticCeiling({"mission.acme.compensate"}), reason="an operator asks for the undo")
    assert w.undone == ["a"] and w.guard.outstanding(KEY) == []


def test_an_ambiguous_failure_does_not_wedge_a_limit_sized_for_a_retry(tmp_path):
    w = World(tmp_path, grants=(Grant("*"), Grant("compensate:*", max_calls=2)))

    def lost(_):
        raise ConnectionError("reply lost")
    w.client._handlers["res.undo_a"] = lost
    w.run()
    assert w.lease(1)["state"] == "unknown"                        # counted: it may have run
    w.client._handlers["res.undo_a"] = lambda i: (w.undone.append("a"), {"undone": True, "executed": True})[1]
    w.retry()                                                      # the person's retry: the provider has recovered
    assert w.undone == ["a"] and w.lease(2)["state"] == "settled"
    lease = w.lease(1)
    assert lease["state"] == "released" and lease["meta"]["reconcile_status"] == "released_by_person_retry"      # the unknown attempt stays visible
    assert any("reply lost" in e["reason"] for e in w.events("CompensationFailed"))


def test_a_retry_on_a_rebuilt_mission_before_the_resume_grant_takes_nothing(tmp_path):
    w = failed_mission(tmp_path)
    rt2 = w.boot()
    rt2.rehydrate(w.m.id)
    with pytest.raises(ResumeNotAuthorized):
        rt2.compensation_intervention(w.m.id, "retry", reason="try the undo again", principal=authn("ops", tenant="acme"))
    assert w.lease(1) is None and w.undone == [] and not w.events("CompensationFailed")
    rt2.grant_resume(w.m.id, principal=authn("owner", tenant="acme"), ceiling=StaticCeiling({"evidence.acme"}), scope="acme")
    rt2.compensation_intervention(w.m.id, "retry", reason="try the undo again", principal=authn("ops", tenant="acme"))
    assert w.undone == ["a"] and w.lease(1)["state"] == "settled"


def test_issuing_and_revoking_need_the_resume_grant_on_a_rebuilt_mission(tmp_path):
    w = revoked_world(tmp_path)
    rt2 = w.boot()
    rt2.rehydrate(w.m.id)
    with pytest.raises(ResumeNotAuthorized):
        rt2.authorize_undo(w.m.id, principal=owner(), ceiling=OWNER, reason="the customer asked for the change to be reversed")
    assert not w.events("UndoAuthorizationIssued")


def test_a_new_undo_authorization_is_valid_after_a_tenant_wide_revocation(tmp_path):
    w = revoked_world(tmp_path)
    w.envelopes.revoke_all("acme")
    rec = issue(w)
    assert w.guard.check_compensation(rec["key"], "acme", "res.a").allowed
    w.retry()
    assert w.undone == ["a"] and w.lease(1)["state"] == "settled"


# the undo authorization stands in for a revoked or expired authority, and for nothing else
def forbidding_world(tmp_path, *, revoked):
    w = World(tmp_path, grants=WITH_UNDO, revoke_on_failure=revoked)
    now = time.time()
    forbidden = AuthorityEnvelope(tenant="acme", principal="owner", mission_id=KEY, issued_at=now - 10, expires_at=now + 3600,
                                  grants=tuple(WITH_UNDO), forbidden=("compensate:*",), budget=AutonomyBudget(usd=100, max_actions=100))
    w.envelopes.put(forbidden)
    w.run()
    return w


@pytest.mark.parametrize("revoked", [False, True], ids=["forbidden", "revoked-and-forbidden"])
def test_the_undo_authorization_never_stands_in_for_a_forbidden_undo(tmp_path, revoked):
    w = forbidding_world(tmp_path, revoked=revoked)
    issue(w)
    w.retry()
    assert w.undone == [] and w.lease(1) is None and w.lease(2) is None


def test_the_undo_authorization_never_stands_in_for_a_missing_grant(tmp_path):
    w = World(tmp_path, grants=(Grant("*"),), revoke_on_failure=True)             # revoked, and the envelope never granted the undo
    w.run()
    issue(w)
    w.retry()
    assert w.undone == [] and w.lease(1) is None


def test_the_undo_authorization_stands_in_for_an_expired_authority(tmp_path):
    w = World(tmp_path, grants=WITH_UNDO)
    real = w.client._handlers["crm.finish"]

    def finish(i):
        w.guard.clock = lambda: time.time() + 4000               # the mission's authority (an hour) lapses while it is failing; the undo authorization (a day) will not
        return real(i)
    w.client._handlers["crm.finish"] = finish
    w.run()
    assert w.undone == [] and [d["rule"] for d in w.events("CompensationDenied")] == ["expired"]
    w.rt.authorize_undo(w.m.id, principal=owner(), ceiling=OWNER, reason="the customer asked for the change to be reversed", ttl_s=86400)
    w.retry()
    assert w.undone == ["a"]


# the log is not trusted for the key
def test_a_logged_authorization_must_name_this_missions_own_envelope(tmp_path):
    w = revoked_world(tmp_path)
    now = time.time()
    other = AuthorityEnvelope(tenant="acme", principal="owner", mission_id="other-mission-env", issued_at=now - 10, expires_at=now + 3600,
                              grants=(Grant("compensate:*"),), budget=AutonomyBudget(usd=100, max_actions=100))
    w.envelopes.put(other)
    for forged in ({"key": "other-mission-env", "envelope_digest": other.digest()},
                   {"key": f"undo:{w.m.id}:1", "envelope_digest": other.digest()},             # right shape, nothing stored under it
                   {"key": f"undo:{w.m.id}:x", "envelope_digest": other.digest()}):
        w.rt.store.append("UndoAuthorizationIssued", w.m.id, {**forged, "issuer": {"id": "owner"}, "node_ids": [w.node.id],
                                                               "capabilities": ["res.a"], "expires_at": now + 3600})
        w.retry()
        assert w.undone == [] and w.lease(1) is None


def test_a_stored_envelope_that_is_not_the_recorded_one_is_not_used(tmp_path):
    w = revoked_world(tmp_path)
    rec = issue(w)
    swapped = w.envelopes.get(rec["key"])
    from dataclasses import replace
    w.envelopes.put(replace(swapped, grants=(Grant("compensate:*"), Grant("compensate:res.*", max_calls=99))))     # changed after it was issued
    w.retry()
    assert w.undone == []


# ── a live send is never recovered (N1) ─────────────────────────────────────────────────────────────────────────────
def test_a_second_process_does_not_recover_or_resend_an_undo_that_is_being_sent(tmp_path, monkeypatch):
    import threading
    from agentic_os.mission import compensation_runner
    from agentic_os.mission.compensation_runner import InterventionError
    w = failed_mission(tmp_path, calls=2)
    # the two server processes do not share their per-node locks
    monkeypatch.setattr(compensation_runner, "_lock", lambda *a: threading.Lock())
    sending, release = threading.Event(), threading.Event()

    def slow(_):
        w.undone.append("a")
        sending.set()
        assert release.wait(10)
        return {"undone": True, "executed": True}
    w.client._handlers["res.undo_a"] = slow
    first = threading.Thread(target=w.retry)
    first.start()
    assert sending.wait(10)
    rt_b = w.boot()                                                    # the other process: its own runtime over the same files
    rt_b.rehydrate(w.m.id)
    rt_b.grant_resume(w.m.id, principal=authn("owner", tenant="acme"), ceiling=StaticCeiling({"evidence.acme"}), scope="acme")
    with pytest.raises(InterventionError):
        rt_b.compensation_intervention(w.m.id, "retry", reason="try the undo again", principal=w.decider("b"))
    assert w.undone == ["a"] and w.lease(1)["state"] == "dispatched" and not w.events("CompensationFailed")     # nothing was recorded over it
    release.set()
    first.join(10)
    assert w.undone == ["a"] and w.lease(1)["state"] == "settled" and w.events("CompensationVerified")


def test_two_real_processes_send_the_undo_once(tmp_path):
    import os
    import subprocess
    import sys
    from agentic_os.mission.compensation_runner import InterventionError
    w = failed_mission(tmp_path, calls=2)
    markers = tmp_path / "markers"
    markers.mkdir()
    (markers / "delay").write_text("4")
    counted = lambda i: (markers / "calls").open("a").write("undo\n") or {"undone": True, "executed": True}      # noqa: E731
    w.client._handlers["res.undo_a"] = counted                                     # this process, should it ever send
    child = subprocess.Popen([sys.executable, "-m", "tests._undo_child", str(tmp_path), w.m.id, str(markers)],
                             cwd=str(__import__("pathlib").Path(__file__).resolve().parents[1]), env=dict(os.environ))
    try:
        deadline = time.time() + 60
        while not (markers / "sending").exists():
            assert child.poll() is None and time.time() < deadline, "the other process did not start sending"
            time.sleep(0.05)
        rt = w.boot()
        rt.rehydrate(w.m.id)
        rt.grant_resume(w.m.id, principal=authn("owner", tenant="acme"), ceiling=StaticCeiling({"evidence.acme"}), scope="acme")
        for action in ("retry", "approve"):
            with pytest.raises(InterventionError):
                rt.compensation_intervention(w.m.id, action, reason="try the undo again", node_id=w.node.id, principal=w.decider("parent"))
        assert w.lease(1)["state"] == "dispatched" and w.lease(1)["meta"]["send_claim"]["pid"] == child.pid
        assert (markers / "calls").read_text().count("undo") == 1                       # the live send was neither recovered nor resent
        assert child.wait(60) == 0
    finally:
        if child.poll() is None:
            child.kill()
    assert (markers / "calls").read_text().count("undo") == 1 and w.lease(1)["state"] == "settled"


def test_a_claim_of_a_dead_or_expired_sender_is_recovered(tmp_path):
    from agentic_os.mission.compensation_runner import _boot_id, _pid_namespace
    from agentic_os.mission.fork_join import _HOST
    here = {"host": _HOST, "boot": _boot_id(), "pidns": _pid_namespace()}
    for name, claim, recovered in (
            ("dead-pid", {"owner": "x", **here, "pid": 2 ** 22 + 7, "expires_at": time.time() + 999}, True),
            ("expired-elsewhere", {"owner": "x", "host": "elsewhere", "pid": 1, "expires_at": time.time() - 5}, True),
            ("live-elsewhere", {"owner": "x", "host": "elsewhere", "pid": 1, "expires_at": time.time() + 999}, False),
            # the same hostname after another boot, or in another PID namespace (a container): its pid cannot be observed from here
            ("other-boot", {"owner": "x", **{**here, "boot": here["boot"] + "-earlier"}, "pid": 2 ** 22 + 7, "expires_at": time.time() + 999}, False),
            ("other-pid-namespace", {"owner": "x", **{**here, "pidns": here["pidns"] + "-other"}, "pid": 2 ** 22 + 7, "expires_at": time.time() + 999}, False)):
        (tmp_path / name).mkdir()
        w = failed_mission(tmp_path / name)
        stop_at_undo_dispatch(w)
        with pytest.raises(Stop):
            w.retry()
        w.guard.annotate(w.lease(1)["lease_id"], send_claim=claim)                      # what a sender that died (or lives elsewhere) left
        if recovered:
            w.rt.compensation_intervention(w.m.id, "acknowledge", reason="removed by hand", principal=w.decider("ops"))
        else:
            with pytest.raises(Exception, match="nothing to acknowledge"):                  # the sender lives: there is nothing to acknowledge yet
                w.rt.compensation_intervention(w.m.id, "acknowledge", reason="removed by hand", principal=w.decider("ops"))
        assert bool(w.events("CompensationFailed")) is recovered, name
        if not recovered:
            assert interrupted_items(w) == ["compensation_interrupted"] and w.lease(1)["state"] == "reserved"


# ── returning a reservation is a decision (N2) ──────────────────────────────────────────────────────────────────────
def lost_reply_world(tmp_path, calls):
    w = World(tmp_path, grants=(Grant("*"), Grant("compensate:*", max_calls=calls)))

    def lost(_):
        raise ConnectionError("reply lost")
    w.client._handlers["res.undo_a"] = lost
    w.run()
    w.client._handlers["res.undo_a"] = working(w)
    return w


def test_a_requester_credential_cannot_return_the_reservation_of_an_unanswered_undo(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    w = lost_reply_world(tmp_path / "a", calls=3)
    requester = authn("agent", tenant="acme", roles=("requester",), method="control-token")
    w.rt.compensation_intervention(w.m.id, "retry", reason="try the undo again", principal=requester)
    assert w.lease(1)["state"] == "unknown" and "released_reservations" not in w.events("CompensationRetryRequested")[-1]
    w2 = lost_reply_world(tmp_path / "b", calls=3)
    w2.rt.compensation_intervention(w2.m.id, "retry", reason="try the undo again", principal=w2.decider("ops"))
    assert w2.lease(1)["state"] == "released"                                                 # an approver credential decides
    (tmp_path / "c").mkdir()
    w3 = lost_reply_world(tmp_path / "c", calls=3)
    person = authn("owner", tenant="acme", method="projects-sign-in")
    w3.rt.compensation_intervention(w3.m.id, "retry", reason="try the undo again", principal=person)
    assert w3.lease(1)["state"] == "released"                                                 # so does a signed-in person


def test_the_sends_that_may_have_taken_effect_are_counted_and_never_refunded(tmp_path):
    w = lost_reply_world(tmp_path, calls=1)
    used = lambda: w.ledger.used(KEY)                                                      # noqa: E731
    assert used()["g1:sends"] == 1.0 and used()["g1:calls"] == 1.0
    w.retry()                                                                              # an approver says it did not take effect: the call is returned ...
    assert w.lease(1)["state"] == "released" and used()["g1:calls"] == 0.0
    assert used()["g1:sends"] == 1.0                                                       # ... the send stays counted, and the owner's limit of 1 holds
    assert w.undone == [] and [d["rule"] for d in w.events("CompensationDenied")][-1] == "grant_limit"
    w.envelope((Grant("*"), Grant("compensate:*", max_calls=2)))                           # only the owner raises it
    w.retry()
    assert w.undone == ["a"] and used()["g1:sends"] == 2.0


def test_a_call_the_operator_says_changed_nothing_is_not_a_send(tmp_path):
    w = World(tmp_path, grants=(Grant("*"), Grant("compensate:*", max_calls=1)))
    w.client._handlers["res.undo_a"] = lambda i: (_ for _ in ()).throw(NotApplied("nothing was applied"))
    w.run()
    assert w.ledger.used(KEY).get("g1:sends", 0.0) == 0.0 and w.ledger.used(KEY).get("g1:calls", 0.0) == 0.0


# ── the result of a release is checked (N3) ─────────────────────────────────────────────────────────────────────────
def test_a_reservation_another_process_dispatched_meanwhile_is_not_recorded_as_unsent(tmp_path):
    w = failed_mission(tmp_path)
    stop_at_undo_dispatch(w)
    with pytest.raises(Stop):
        w.retry()
    lease_id = w.lease(1)["lease_id"]
    real = w.guard.release

    def race(lid):
        w.guard.dispatch_once(lid)                                                          # the other process wins between the read and the release
        return real(lid)
    w.guard.release = race
    w.rt.compensation_intervention(w.m.id, "acknowledge", reason="removed by hand", principal=w.decider("ops"))
    w.guard.release = real
    failed = w.events("CompensationFailed")
    assert failed and failed[-1].get("uncertain") is True and "not_sent" not in failed[-1]["reason"]
    assert w.guard.lease(lease_id)["state"] in ("dispatched", "unknown")


def test_a_claim_records_the_boot_and_the_pid_namespace_next_to_host_and_pid(tmp_path):
    from agentic_os.mission.compensation_runner import SendClaim
    c = SendClaim(World(tmp_path, grants=ONE_CALL).rt)
    try:
        meta = c.meta
    finally:
        c.end()
    assert {"owner", "host", "pid", "boot", "pidns", "expires_at"} <= set(meta)


# ── a refusal by the send count is not an attempt (M1) ──────────────────────────────────────────────────────────────
def test_a_refusal_by_the_send_count_does_not_use_up_attempts_and_the_owners_extension_works(tmp_path):
    w = lost_reply_world(tmp_path, calls=1)                 # one call sized, and it was spent on a reply that never came
    for _ in range(5):
        w.retry()                                           # an approver says it did not take effect: refused by the send count each time
    assert w.undone == [] and {d["rule"] for d in w.events("CompensationDenied")} == {"grant_limit"}
    assert w.ledger.used(KEY)["g1:sends"] == 1.0 and w.lease(1)["state"] == "released"
    w.envelope((Grant("*"), Grant("compensate:*", max_calls=3)))      # the owner raises the limit
    w.retry()
    assert w.undone == ["a"] and w.m.state is not MissionState.COMPENSATION_FAILED


def test_a_stop_after_the_send_was_counted_and_before_the_call_does_not_wedge_the_owners_extension(tmp_path):
    w = failed_mission(tmp_path, calls=1)
    calls = []

    class Stopping:
        def compensate(self, *a, **k):
            calls.append(1)
            raise Stop("counted, not yet sent")
    real = w.rt._executor_for
    w.rt._executor_for = lambda m: Stopping()
    with pytest.raises(Stop):
        w.retry()
    w.rt._executor_for = real
    assert w.ledger.used(KEY)["g1:sends"] == 1.0 and w.undone == []
    w.retry()                                               # recovered as uncertain; the limit of 1 holds: refused, and that is no attempt
    w.retry()
    w.envelope((Grant("*"), Grant("compensate:*", max_calls=3)))
    w.retry()
    assert w.undone == ["a"]


# ── begin_send fails closed; the uncount follows a successful release ───────────────────────────────────────────────
def reserved_lease(w):
    node = w.node
    lease_id, refusal = w.rt._reserve_compensation(w.m, node, 1)
    assert refusal is None and lease_id
    return lease_id


def test_begin_send_sends_nothing_when_the_limit_cannot_be_read(tmp_path):
    from agentic_os.mission.compensation_runner import begin_send
    w = failed_mission(tmp_path, calls=1)
    lease_id = reserved_lease(w)
    real = w.envelopes.get

    def unreadable(key):
        raise OSError("store unreadable")
    w.envelopes.get = unreadable
    try:
        assert begin_send(w.rt, lease_id) == "authority_unreadable"
    finally:
        w.envelopes.get = real
    assert w.guard.lease(lease_id)["state"] == "released" and w.ledger.used(KEY).get("g1:sends", 0.0) == 0.0


def test_a_send_is_taken_back_from_the_count_only_when_its_reservation_was_released(tmp_path):
    from agentic_os.mission.compensation_runner import _close_reservation, begin_send
    w = failed_mission(tmp_path, calls=2)
    lease_id = reserved_lease(w)
    assert begin_send(w.rt, lease_id) == "" and w.ledger.used(KEY)["g1:sends"] == 1.0
    real = w.guard.reconcile
    w.guard.reconcile = lambda *a, **k: False               # the reservation was settled by someone else meanwhile
    try:
        _close_reservation(w.rt, lease_id, "not_sent")
    finally:
        w.guard.reconcile = real
    assert w.ledger.used(KEY)["g1:sends"] == 1.0
    _close_reservation(w.rt, lease_id, "not_sent")
    assert w.ledger.used(KEY)["g1:sends"] == 0.0
