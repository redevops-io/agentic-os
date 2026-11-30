"""W4, the calendar operations behind the outbound boundary: availability read, event create, reschedule, cancel, on a Google-shaped and a Graph-shaped calendar.

FIXTURE-TESTED: the calendars are ``integration.calendar_sim`` (one SQLite file speaking each provider's REST shapes), no network, no account. Nothing here is a
provider's real behaviour beyond what these tests state.
"""
from __future__ import annotations

import threading

import pytest

from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.integration import calendar_ops, calendar_sim
from agentic_os.integration.calendar_adapters import ADAPTER_CLASSES
from agentic_os.integration.outbound import DispatchTicket, TicketMint, UngovernedDispatch
from agentic_os.integration.outbox import Effect
from tests.outbound_world import T, World

BINDINGS = [("b-cal", "google_calendar"), ("b-msal", "microsoft_graph_calendar")]
START, END = "2027-01-20T09:00:00Z", "2027-01-20T09:30:00Z"


def ts(text: str) -> float:
    return calendar_ops.epoch(calendar_ops.instant(text))


def cal_args(key: str, *, bid: str = "b-cal", start: str = START, end: str = END, **kw):
    a = dict(binding_id=bid, start=start, end=end, title="Intro call", contact_ref="lead-1", timezone="Europe/Berlin", buffer_minutes=0, idempotency_key=key)
    a.update(kw)
    return a


@pytest.fixture
def w(tmp_path):
    return World(tmp_path / "w")


def book(w: World, key: str = "k-book-1", **kw):
    """Create through the gateway the way a person-approved booking runs: parked, approved, then executed."""
    a = cal_args(key, **kw)
    assert w.call("calendar.event.create", a).status is GatewayStatus.PENDING_APPROVAL
    w.approve(a)
    r = w.call("calendar.event.create", a)
    return a, r


# ═══ the boundary ═══════════════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("bid,provider", BINDINGS)
def test_a_calendar_adapter_acts_or_reads_only_with_a_ticket_the_boundary_issued(w, bid, provider):
    e = Effect(tenant=T, binding_id=bid, provider=provider, operation="calendar.event.create", idempotency_key="k-direct", payload={"start": START, "end": END})
    ad = w.adapters[provider](w.bindings.get(T, bid), "sim-key-cal" if provider == "google_calendar" else "sim-key-msal")
    read = Effect(tenant=T, binding_id=bid, provider=provider, operation="calendar.availability.read", idempotency_key="k-read", payload={"start": START, "end": END})
    for ticket in (None, "ticket", DispatchTicket(e.effect_id, 1, "n", "00" * 32), TicketMint().issue(e.effect_id, 1), w.mint.issue("another-effect", 1)):
        with pytest.raises(UngovernedDispatch):
            ad.deliver(e, ticket, "tok")
        with pytest.raises(UngovernedDispatch):
            ad.read(read, ticket)
    assert w.cal.attempts() == [] and w.cal.events() == []
    out = ad.read(read, w.mint.issue(read.effect_id, 0))                          # only a ticket the boundary's own mint issued for THIS request works
    assert out["busy"] == []


@pytest.mark.parametrize("bid,provider", BINDINGS)
def test_a_booking_waits_for_a_person_then_makes_one_event_and_invites_nobody(w, bid, provider):
    a = cal_args("k-one", bid=bid)
    r = w.call("calendar.event.create", a)
    assert r.status is GatewayStatus.PENDING_APPROVAL and w.cal.events() == [] and w.cal.attempts() == []
    row = w.boundary.approvals.get(T, w.eid(a))
    assert row["status"] == "pending" and '"start": "2027-01-20T09:00:00Z"' in row["effect"]
    w.approve(a)
    r = w.call("calendar.event.create", a)
    assert r.status is GatewayStatus.OK and r.output["state"] == "sent" and r.output["authority"]["kind"] == "approval" and r.output["provider_ref"]
    [ev] = w.cal.events()
    assert (ev["start"], ev["end"]) == (ts(START), ts(END)) and ev["title"] == "Intro call" and ev["source"] == "api"
    assert ev["ext"]["aos_key"].startswith("aos-") and ev["ext"]["aos_contact"] == "lead-1"
    assert w.cal.invitations() == []                                              # the provider is never asked to invite anybody
    # the same key again is the same effect: nothing is made twice
    again = w.call("calendar.event.create", a)
    assert again.output["effect_id"] == r.output["effect_id"] and len(w.cal.events()) == 1


def test_times_are_normalized_so_an_approval_binds_one_instant_however_it_was_spelled(w):
    a = cal_args("k-spell", start="2027-01-20T10:00:00+01:00", end="2027-01-20T10:30:00+01:00")
    assert w.call("calendar.event.create", a).status is GatewayStatus.PENDING_APPROVAL
    row = w.boundary.approvals.get(T, w.eid(a))
    assert '"start": "2027-01-20T09:00:00Z"' in row["effect"] and '"end": "2027-01-20T09:30:00Z"' in row["effect"]
    for i, bad in enumerate((dict(start="2027-01-20T09:00:00", end="2027-01-20T09:30:00"), dict(start=END, end=START), dict(start=START, end="2027-01-22T09:00:00Z"), dict(timezone="Mars/Base"))):
        r = w.call("calendar.event.create", cal_args(f"k-bad-{i}", **bad))
        assert r.output["state"] == "refused" and r.output["code"] == "invalid_request", bad


def test_a_calendar_write_cannot_carry_an_attendee_or_a_provider_invitation(w):
    r = w.call("calendar.event.create", dict(cal_args("k-att"), attendees=["lead1@example.invalid"]))
    assert r.status is GatewayStatus.ERROR and "invalid_arguments" in r.error
    assert w.cal.events() == [] and w.cal.invitations() == []


@pytest.mark.parametrize("bid,provider", BINDINGS)
def test_a_taken_time_is_refused_with_a_typed_conflict_and_nothing_is_written(w, bid, provider):
    w.cal.owner_books("primary", ts(START) + 600, ts(END) + 600, "Dentist")        # the owner's own booking overlaps the slot
    a, r = book(w, "k-conflict", bid=bid)
    assert r.status is GatewayStatus.OK and r.output["state"] == "failed" and r.output["code"] == "slot_conflict" and r.output["executed"] is False
    assert [e["source"] for e in w.cal.events()] == ["owner"]                      # only the owner's event: ours was never written
    assert w.cal.invitations() == []
    row = w.row(a)
    assert row["state"] == "failed" and row["failure_code"] == "slot_conflict"
    again = w.call("calendar.event.create", a)                                     # a typed refusal is final and replayable: asking again changes nothing
    assert again.output["code"] == "slot_conflict" and len(w.cal.events()) == 1


@pytest.mark.parametrize("bid", ["b-cal", "b-msal"])
def test_the_buffer_is_kept_clear_on_both_sides(w, bid):
    w.cal.owner_books("primary", ts(START) - 3600, ts(START) - 600, "Earlier call")        # ends ten minutes before the slot
    _, r = book(w, "k-buf-0", bid=bid, buffer_minutes=5)
    assert r.output["state"] == "sent"                                              # ten minutes of room is enough for a five minute buffer
    _, r = book(w, "k-buf-1", bid=bid, start="2027-01-20T12:00:00Z", end="2027-01-20T12:30:00Z", buffer_minutes=15)
    assert r.output["state"] == "sent"
    w.cal.owner_books("primary", ts("2027-01-20T12:35:00Z"), ts("2027-01-20T13:00:00Z"), "Next call")
    _, r = book(w, "k-buf-2", bid=bid, start="2027-01-20T14:00:00Z", end="2027-01-20T14:30:00Z", buffer_minutes=0)
    assert r.output["state"] == "sent"
    _, r = book(w, "k-buf-3", bid=bid, start="2027-01-20T13:05:00Z", end="2027-01-20T13:35:00Z", buffer_minutes=10)
    assert r.output["state"] == "failed" and r.output["code"] == "slot_conflict"       # five minutes after the owner's call is inside a ten minute buffer


# ── the race: someone books the same time between the re-read and the create ───────────────────────
@pytest.mark.parametrize("bid", ["b-cal", "b-msal"])
def test_a_booking_made_by_someone_else_between_the_check_and_the_create_is_detected_and_ours_is_taken_back(w, bid):
    fired = []

    def owner_gets_there_first(sim, *, calendar, event_id, start, end):
        if not fired and not event_id.startswith("own"):
            fired.append(1)
            sim.owner_books(calendar, start, end, "Booked at the same moment")      # created BEFORE ours: it was there when the check passed? no: after, but earlier than our row

    w.cal.hooks["before_insert"] = owner_gets_there_first
    a, r = book(w, "k-race", bid=bid)
    assert fired == [1]
    assert r.output["state"] == "failed" and r.output["code"] == "slot_conflict" and "taken back" in (w.row(a)["last_error"] or "")
    live = [e for e in w.cal.events() if e["status"] != "cancelled"]
    assert [e["source"] for e in live] == ["owner"]                                  # the owner's booking stands, ours was deleted again
    assert [e for e in w.cal.events(include_deleted=True) if e["source"] == "api" and e["deleted"]]
    assert w.cal.invitations() == []


def test_a_booking_the_owner_makes_after_ours_is_theirs_and_the_read_reports_the_overlap(w):
    a, r = book(w, "k-first")
    assert r.output["state"] == "sent"
    w.clock.t += 60                                                                # a minute later
    w.cal.owner_books("primary", ts(START) + 300, ts(END) + 300, "Booked later")
    rd = w.call("calendar.event.read", dict(binding_id="b-cal", event_ref=r.output["provider_ref"]))
    d = rd.output["data"]
    assert d["status"] == "active" and d["event"]["ours"] is True and len(d["overlaps"]) == 1 and d["overlaps"][0]["earlier"] is False


def test_two_workers_booking_the_same_time_make_exactly_one_event(w, tmp_path):
    args = [cal_args(f"k-par-{i}") for i in range(6)]
    for a in args:
        w.call("calendar.event.create", a)
        w.approve(a)
    outs, errs = [], []

    def run(a):
        try:
            outs.append(w.call("calendar.event.create", a).output)
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ths = [threading.Thread(target=run, args=(a,)) for a in args]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert not errs
    assert sorted(o["state"] for o in outs) == ["failed"] * 5 + ["sent"] and {o["code"] for o in outs if o["state"] == "failed"} == {"slot_conflict"}
    assert len([e for e in w.cal.events() if e["status"] != "cancelled"]) == 1


def test_the_lock_is_a_lease_a_dead_holder_cannot_wedge_a_calendar(tmp_path):
    from agentic_os.integration.calendar_adapters import CalendarLocks
    from agentic_os.integration.outbox import DefiniteFailure
    a, b = CalendarLocks(str(tmp_path / "l.db"), lease_s=0.2, wait_s=0.05), CalendarLocks(str(tmp_path / "l.db"), lease_s=0.2, wait_s=0.05)
    with a.hold("cal-x"):
        assert a.holder("cal-x")
        with pytest.raises(DefiniteFailure) as e:
            with b.hold("cal-x"):
                pass
        assert e.value.code == "lock_contended"
    with b.hold("cal-x"):                                                           # released
        pass
    a._try("cal-y", "a-process-that-then-died")
    import time
    time.sleep(0.25)
    with b.hold("cal-y"):                                                           # the lease ran out
        pass


# ── unknown outcomes: reconcile by reading the calendar for the idempotency key, never by writing again ──
def test_an_unknown_outcome_on_create_is_reconciled_by_reading_the_calendar_before_any_retry(w):
    w.cal.arm_fault("write", "timeout_after_accept")
    a, r = book(w, "k-unknown")
    assert r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:")
    assert len(w.cal.events()) == 1                                                  # the provider did the work; the caller never heard
    assert w.row(a)["state"] == "unknown_outcome"
    inserts = len([x for x in w.cal.attempts("write") if x["outcome"] == "accepted"])
    for _ in range(2):                                                               # a retry by anyone sends nothing
        assert w.call("calendar.event.create", a).status is GatewayStatus.ERROR
    assert len([x for x in w.cal.attempts("write") if x["outcome"] == "accepted"]) == inserts
    rc = w.boundary.reconcile(T, w.eid(a), actor="person:owner")
    assert rc["state"] == "confirmed" and rc["provider_ref"] == w.cal.events()[0]["id"]
    assert len(w.cal.events()) == 1


def test_an_unknown_outcome_with_no_trace_is_absent_and_only_a_person_releases_it(w):
    w.cal.arm_fault("write", "timeout_before_accept")
    a, r = book(w, "k-absent")
    assert r.status is GatewayStatus.ERROR and w.cal.events() == []
    rc = w.boundary.reconcile(T, w.eid(a), actor="person:owner")
    assert rc["state"] == "failed" and rc["code"] == "absent_at_reconcile"
    assert w.call("calendar.event.create", a).status is GatewayStatus.ERROR              # nothing retries it by itself
    assert w.cal.events() == []
    assert w.boundary.release_for_retry(T, w.eid(a), actor="person:owner", reason="the calendar had no trace of it")
    r2 = w.call("calendar.event.create", a)
    assert r2.output["state"] == "sent" and len(w.cal.events()) == 1


@pytest.mark.parametrize("bid", ["b-cal", "b-msal"])
def test_a_5xx_after_the_work_is_unknown_and_the_reconcile_finds_it(w, bid):
    w.cal.arm_fault("write", "server_error_after_accept")
    a, r = book(w, "k-502", bid=bid)
    assert r.error.startswith("outcome_unknown:") and len(w.cal.events()) == 1
    assert w.boundary.reconcile(T, w.eid(a))["state"] == "confirmed"


def test_a_definite_refusal_and_a_throttle_are_not_unknown(w):
    w.cal.arm_fault("write", "throttled")
    a, r = book(w, "k-429")
    assert r.output["state"] == "failed" and r.output["code"] == "provider_throttled" and w.cal.events() == []
    w.cal.arm_fault("write", "reject")
    _, r = book(w, "k-403", start="2027-01-20T11:00:00Z", end="2027-01-20T11:30:00Z")
    assert r.output["state"] == "failed" and r.output["code"] == "rejected" and w.cal.events() == []
    w.cal.revoke_credential("sim-key-cal")
    _, r = book(w, "k-401", start="2027-01-20T12:00:00Z", end="2027-01-20T12:30:00Z")
    assert r.output["state"] == "failed" and r.output["code"] == "rejected"


# ═══ reschedule and cancel ══════════════════════════════════════════════════════════════════════════
def _move(w, key, ref, start, end, bid="b-cal", **kw):
    a = dict(binding_id=bid, event_ref=ref, start=start, end=end, timezone="Europe/Berlin", buffer_minutes=0, idempotency_key=key, **kw)
    assert w.call("calendar.event.reschedule", a).status is GatewayStatus.PENDING_APPROVAL
    w.approve(a)
    return a, w.call("calendar.event.reschedule", a)


@pytest.mark.parametrize("bid", ["b-cal", "b-msal"])
def test_a_reschedule_moves_the_event_checks_the_new_time_and_is_idempotent(w, bid):
    _, r = book(w, "k-r0", bid=bid)
    ref = r.output["provider_ref"]
    a, r2 = _move(w, "k-r1", ref, "2027-01-20T14:00:00Z", "2027-01-20T14:30:00Z", bid)
    assert r2.output["state"] == "sent"
    [ev] = [e for e in w.cal.events() if e["id"] == ref]
    assert (ev["start"], ev["end"]) == (ts("2027-01-20T14:00:00Z"), ts("2027-01-20T14:30:00Z"))
    assert w.call("calendar.event.reschedule", a).output["effect_id"] == r2.output["effect_id"]       # the same key: the same effect
    patches = len([x for x in w.cal.attempts("write") if x["detail"].startswith("patch")])
    _, r3 = _move(w, "k-r2", ref, "2027-01-20T14:00:00Z", "2027-01-20T14:30:00Z", bid)                  # another key, the time it already has: a no-op, not a second change
    assert r3.output["state"] == "sent" and len([x for x in w.cal.attempts("write") if x["detail"].startswith("patch")]) == patches


def test_a_reschedule_to_a_taken_time_is_refused_and_a_stale_etag_is_typed(w):
    _, r = book(w, "k-s0")
    ref = r.output["provider_ref"]
    w.cal.owner_books("primary", ts("2027-01-20T15:00:00Z"), ts("2027-01-20T16:00:00Z"), "Lunch meeting")
    _, r1 = _move(w, "k-s1", ref, "2027-01-20T15:30:00Z", "2027-01-20T16:00:00Z")
    assert r1.output["state"] == "failed" and r1.output["code"] == "slot_conflict"
    assert w.cal.event("primary", ref)["start"] == ts(START)                                              # not moved
    stale = w.cal.event("primary", ref)["etag"]
    w.cal.patch(credential=None, calendar="primary", event_id=ref, title="Renamed by the owner")          # the owner touched it since it was read
    _, r2 = _move(w, "k-s2", ref, "2027-01-20T17:00:00Z", "2027-01-20T17:30:00Z", expected_etag=stale)
    assert r2.output["state"] == "failed" and r2.output["code"] == "stale_etag"
    assert w.cal.event("primary", ref)["start"] == ts(START)


def test_a_reschedule_of_an_event_that_is_gone_or_not_ours_is_typed_and_changes_nothing(w):
    own = w.cal.owner_books("primary", ts("2027-01-20T18:00:00Z"), ts("2027-01-20T18:30:00Z"), "The owner's own")
    _, r = _move(w, "k-n1", own["id"], "2027-01-20T19:00:00Z", "2027-01-20T19:30:00Z")
    assert r.output["state"] == "failed" and r.output["code"] == "not_ours" and w.cal.event("primary", own["id"])["start"] == ts("2027-01-20T18:00:00Z")
    _, r = _move(w, "k-n2", "does-not-exist", "2027-01-20T19:00:00Z", "2027-01-20T19:30:00Z")
    assert r.output["state"] == "failed" and r.output["code"] == "event_gone"


@pytest.mark.parametrize("bid", ["b-cal", "b-msal"])
def test_a_cancel_is_idempotent_and_never_removes_what_the_owner_made(w, bid):
    _, r = book(w, "k-c0", bid=bid)
    ref = r.output["provider_ref"]

    def cancel(key):
        a = dict(binding_id=bid, event_ref=ref, reason="the lead asked", idempotency_key=key)
        assert w.call("calendar.event.cancel", a).status is GatewayStatus.PENDING_APPROVAL
        w.approve(a)
        return w.call("calendar.event.cancel", a)
    assert cancel("k-c1").output["state"] == "sent"
    assert w.cal.event("primary", ref)["deleted"] == 1
    assert cancel("k-c2").output["state"] == "sent"                                  # cancelling what is already gone is not an error
    own = w.cal.owner_books("primary", ts("2027-01-20T18:00:00Z"), ts("2027-01-20T18:30:00Z"), "The owner's own")
    a = dict(binding_id=bid, event_ref=own["id"], idempotency_key="k-c3")
    w.call("calendar.event.cancel", a)
    w.approve(a)
    r3 = w.call("calendar.event.cancel", a)
    assert r3.output["state"] == "failed" and r3.output["code"] == "not_ours" and w.cal.event("primary", own["id"])["deleted"] == 0


# ═══ reads ══════════════════════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("bid", ["b-cal", "b-msal"])
def test_availability_is_read_through_the_boundary_without_an_approval_and_changes_nothing(w, bid):
    w.cal.owner_books("primary", ts(START), ts(END), "Busy")
    r = w.call("calendar.availability.read", dict(binding_id=bid, start="2027-01-20T00:00:00Z", end="2027-01-21T00:00:00Z"))
    assert r.status is GatewayStatus.OK and r.output["state"] == "read" and r.output["entry_point"] == "rest"
    assert r.output["data"]["busy"] == [{"start": START, "end": END}] and "title" not in str(r.output["data"])        # free/busy only: no titles
    assert w.row(dict(binding_id=bid, idempotency_key="x")) is None and w.outbox.counts()["pending"] == 0
    assert [(x["phase"], x["code"]) for x in w.approvals.audit_rows(T) if x["phase"].startswith("read")] == [("read", "entered"), ("read_result", "read")]
    assert w.cal.events() and len(w.cal.events()) == 1


def test_a_read_is_stopped_by_the_halt_the_connection_the_provider_policy_and_a_missing_grant(w):
    args = dict(binding_id="b-cal", start="2027-01-20T00:00:00Z", end="2027-01-21T00:00:00Z")
    assert w.call("calendar.availability.read", args).output["state"] == "read"
    w.boundary.kill(T, actor="owner", reason="test")
    r = w.call("calendar.availability.read", args)
    assert r.output["state"] == "refused" and r.output["code"] == "halted"
    w.boundary.lift_halt(T, actor="owner")
    assert w.call("calendar.availability.read", dict(args, binding_id="b-nowhere")).output["code"] == "unknown_binding"
    assert w.call("calendar.availability.read", dict(args, binding_id="b-mail")).output["code"] == "unsupported_operation"       # a mail connection has no calendar operations
    from tests.outbound_world import GRANTS
    GRANTS["agent:nocal"] = {"comms.send"}
    r = w.gateway.invoke(w.request("calendar.availability.read", args, subject="agent:nocal"))
    assert r.status is GatewayStatus.DENIED and len(w.cal.attempts("read")) == 1           # the one read that ran; the halted, the unknown-connection and the denied one never reached the calendar


def test_a_read_that_cannot_be_answered_is_an_error_and_nothing_was_changed(w):
    w.cal.arm_fault("read", "timeout_before_accept")
    r = w.call("calendar.availability.read", dict(binding_id="b-cal", start="2027-01-20T00:00:00Z", end="2027-01-21T00:00:00Z"))
    assert r.status is GatewayStatus.ERROR and r.error.startswith("read_failed")
    assert w.call("calendar.availability.read", dict(binding_id="b-cal", start="2027-01-20T00:00:00Z", end="2027-01-21T00:00:00Z")).output["state"] == "read"


def test_the_event_read_finds_an_event_by_the_key_it_was_created_under(w):
    a, r = book(w, "k-lookup")
    rd = w.call("calendar.event.read", dict(binding_id="b-cal", lookup_key="k-lookup"))
    assert rd.output["data"]["found"] is True and rd.output["data"]["event"]["id"] == r.output["provider_ref"]
    assert w.call("calendar.event.read", dict(binding_id="b-cal", lookup_key="never-made")).output["data"]["found"] is False
    assert w.call("calendar.event.read", dict(binding_id="b-cal")).output["code"] == "invalid_request"


# ═══ policy ═════════════════════════════════════════════════════════════════════════════════════════
def test_the_provider_policies_carry_the_recorded_limits_and_say_what_is_unverified():
    from agentic_os.integration.provider_policy_table import load_provider_policies
    pols = {p.provider: p for p in load_provider_policies()}
    g, m = pols["google_calendar"], pols["microsoft_graph_calendar"]
    assert [(q.name, q.limit, q.period_seconds) for q in g.quotas] == [("user_rate", 600, 60)]
    assert [(q.name, q.limit, q.period_seconds) for q in m.quotas] == [("mailbox_rate", 10000, 600)]
    for p in (g, m):
        assert set(p.supported_operations) == {"calendar.availability.read", "calendar.event.read", "calendar.event.create", "calendar.event.reschedule", "calendar.event.cancel"}
        assert p.restricted is True and "NOT read" in p.terms_ref and p.window is None
        assert all(not d.training_allowed and not d.learning_allowed for d in p.data_use)         # no learning or training on calendar data
    assert pols["google_calendar"].cost.metered_by.value == "none"


def test_the_google_user_quota_is_enforced_before_the_provider_is_asked(w):
    args = dict(binding_id="b-cal", start="2027-01-20T00:00:00Z", end="2027-01-21T00:00:00Z")
    for _ in range(600):
        w.quota_probe = w.policies.evaluate(tenant=T, binding_id="b-cal", provider="google_calendar", mode=w.bindings.get(T, "b-cal").mode, environment=w.bindings.get(T, "b-cal").environment,
                                            operation="calendar.availability.read", reserve=True)
    assert w.quota_probe.allowed
    r = w.call("calendar.availability.read", args)
    assert r.output["state"] == "refused" and r.output["code"] == "quota_exceeded:user_rate" and w.cal.attempts("read") == []


def test_every_registered_calendar_capability_is_known_to_the_connector_registry():
    from agentic_os.integration.standing_authorization import registry_operation
    for prov in ("google_calendar", "microsoft_graph_calendar"):
        for op, write in (("calendar.availability.read", False), ("calendar.event.read", False), ("calendar.event.create", True), ("calendar.event.reschedule", True), ("calendar.event.cancel", True)):
            info = registry_operation(prov, op)
            assert info is not None and info.verified and info.write is write, (prov, op)
    assert set(ADAPTER_CLASSES) == {"google_calendar", "microsoft_graph_calendar"}
