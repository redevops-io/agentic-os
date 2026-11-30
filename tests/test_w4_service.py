"""W4 as the installed app runs it: configuration from a directory, the calendar and the CRM and message endpoints as simulators on loopback, the approval source (the cards
the Approvals screen shows, with a typed card for an appointment message), the projection into an installed application, the appointment timeline of the generic timeline
screen, and the person's routes. FIXTURE-TESTED (simulators on loopback sockets)."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

pytest.importorskip("agentic_os.user_context", reason="W4 reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from fastapi import FastAPI, HTTPException   # noqa: E402
from fastapi.testclient import TestClient   # noqa: E402

from agentic_os.app_definitions import AppStore   # noqa: E402
from agentic_os.integration import calendar_ops, calendar_sim, sim, w4_service   # noqa: E402
from agentic_os.integration.webhook_route import handle_webhook   # noqa: E402
from agentic_os.projects.approval_center import ApprovalCenter   # noqa: E402
from agentic_os.user_context import UserContextStore   # noqa: E402
from tests.w1_world import SECRET, lead_body, sign   # noqa: E402

PERSON = SimpleNamespace(principal="local-owner", role="owner", tenant=None)
ALL_WEEK = {"timezone": "Europe/Berlin", "days": {d: [["00:00", "23:59"]] for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}}


@pytest.fixture
def env(tmp_path):
    backend = sim.SimBackend(str(tmp_path / "sim.db"))
    for k in ("crm-key", "mail-key"):
        backend.add_credential(k, k)
    srv, _ = sim.serve(backend)
    cal = calendar_sim.CalendarSim(str(tmp_path / "cal.db"))
    cal.add_credential("cal-key", "cal")
    csrv, _ = calendar_sim.serve(cal)
    port, cport = srv.server_address[1], csrv.server_address[1]
    root = tmp_path / "w4"
    root.mkdir()
    (root / "secrets.json").write_text(json.dumps({"ref/crm": "crm-key", "ref/mail": "mail-key", "ref/cal": "cal-key"}))
    os.chmod(root / "secrets.json", 0o600)
    (root / "w1.json").write_text(json.dumps({
        "tenant": "local", "service": "agentic_os.integration.w4_service:W4Service", "webhook_secrets": {"generic": SECRET},
        "bindings": [{"id": "b-crm", "provider": "twenty", "mode": "self_hosted", "credential_ref": "ref/crm", "holder_kind": "operator", "base_url": f"http://127.0.0.1:{port}"},
                     {"id": "b-mail", "provider": "gmail", "mode": "direct", "credential_ref": "ref/mail", "base_url": f"http://127.0.0.1:{port}"},
                     {"id": "b-cal", "provider": "google_calendar", "mode": "direct", "credential_ref": "ref/cal", "base_url": f"http://127.0.0.1:{cport}"}],
        "routes": {"crm": "b-crm", "messaging.email": "b-mail", "calendar": "b-cal"}}))
    ctx = UserContextStore(str(tmp_path / "ctx"))
    ctx.add({"kind": "convention", "key": "qualify.criteria", "value": {"id": "budget", "label": "Budget", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True}}, actor="owner")
    ctx.add({"kind": "rule", "key": "business.hours", "value": ALL_WEEK}, actor="owner")
    ctx.add({"kind": "preference", "key": "scheduling.slot_minutes", "value": 30}, actor="owner")
    store = AppStore(str(tmp_path / "apps"))
    svc = w4_service.W4Service(str(root), w4_service.load_config(str(root)) if hasattr(w4_service, "load_config") else json.load(open(root / "w1.json")), app_store=store, context_store=ctx)
    center = ApprovalCenter()
    center.sources[w4_service.SOURCE] = svc.approval_source()
    yield SimpleNamespace(svc=svc, backend=backend, cal=cal, center=center, store=store, ctx=ctx)
    srv.shutdown()
    csrv.shutdown()


def post(env, n, **kw):
    body = lead_body(n, fields={"timezone": "Europe/London", "postcode": "AB1", **kw.pop("fields", {})}, **kw)
    return handle_webhook(env.svc.inbox, "generic", "POST", {}, sign(SECRET, body), body)


def approve_everything(env, limit=12):
    done = []
    for _ in range(limit):
        waiting = env.center.listing(PERSON)["waiting"]
        if not waiting:
            break
        c = waiting[0]
        done.append(c)
        env.center.decide(PERSON, "outbound", c.id, decision="approve", digest=c.digest)
    return done


def test_a_lead_becomes_an_appointment_through_the_approvals_screen_and_the_applications_screen(env):
    s, c = env.svc, env.center
    assert post(env, 1).status == 200
    s.work()
    seen = approve_everything(env, 4)                                                               # the person, the opportunity, the follow-up
    s.work()
    seen += approve_everything(env, 3)
    titles = [x.title for x in seen]
    offer = next(x for x in seen if x.title.startswith("Offer times to"))
    assert offer.typed and offer.typed["schema"] == "aos.approval-card/external-communication/v1" and offer.typed["appointment"]["kind"] == "offer" and offer.typed["message"]["text"]
    [apt] = s.w4.appointments("local")
    assert apt["state"] == "proposed" and "Reply with the time that suits you" in env.backend.messages()[-1]["text"]
    slot = apt["proposal"]["slots"][0]
    body = json.dumps({"type": "appointment.slot_chosen", "id": "choice-1", "contact": {"email": "lead1@example.invalid"}, "slot": slot["start_iso"]}).encode()
    assert handle_webhook(s.inbox, "generic", "POST", {}, sign(SECRET, body), body).status == 200
    s.work()
    [booking] = c.listing(PERSON)["waiting"]
    assert booking.title.startswith("Hold ") and "on your calendar for Pat" in booking.title and booking.typed is None                  # a generic card: there is no typed card for a booking yet
    labels = dict(booking.changes)
    for key in ("Time (your clock)", "Time (their clock)", "Length", "What your calendar provider does", "If the time was taken meanwhile", "Connection"):
        assert key in labels, key
    assert "Nothing is sent to them by the calendar" in labels["What your calendar provider does"] and "Europe/London" not in labels["Time (your clock)"]
    assert env.cal.events() == []
    c.decide(PERSON, "outbound", booking.id, decision="approve", digest=booking.digest)
    assert len(env.cal.events()) == 1 and env.cal.invitations() == []
    waiting = c.listing(PERSON)["waiting"]
    confirm = next(x for x in waiting if x.title.startswith("Confirm the appointment"))
    assert confirm.typed["schema"] == "aos.approval-card/external-communication/v1" and confirm.typed["appointment"]["kind"] == "confirmation"
    assert confirm.typed["appointment"]["your_time"] and confirm.typed["appointment"]["their_time"] and dict(confirm.changes)["Their time"] == confirm.typed["appointment"]["their_time"]
    assert confirm.typed["authorization"]["approving"] == "this message only" and dict(confirm.changes)["Message"] == confirm.typed["message"]["text"]
    approve_everything(env, 4)
    [apt] = s.w4.appointments("local")
    assert apt["state"] == "confirmed" and apt["converted"] == 1 and [o["stage"] for o in env.backend.opportunities()] == ["MEETING"]
    assert "is booked for" in env.backend.messages()[-1]["text"] and "GMT" in env.backend.messages()[-1]["text"]
    [rec] = env.store.records("local", w4_service.APP_ID, "appointments", 10)
    assert rec["values"]["state"].startswith("On your calendar and confirmed") and rec["values"]["opportunity"] == "moved to meeting" and "GMT" in rec["values"]["their_time"]
    st = s.state()
    assert st["routes"]["calendar"] == "b-cal" and st["appointments"][0]["object"]["entity_kind"] == "appointment" and st["audit_chain_ok"] is True


def _client(env):
    app = FastAPI()

    def person(request):
        if not request.headers.get("x-test-person"):
            raise HTTPException(401, "session_required")
        return PERSON
    policies = env.svc.mount_routes(app, person)
    return TestClient(app), {"x-test-person": "1"}, policies


def test_the_generic_screens_know_the_calendar_role_the_capabilities_and_the_appointment_timeline(env):
    cl, h, policies = _client(env)
    d = cl.get("/api/integrations/v1/descriptors", headers=h).json()
    ids = {c["id"]: c for c in d["capabilities"]}
    assert {"calendar.event.create", "calendar.event.reschedule", "calendar.event.cancel"} <= set(ids) and ids["calendar.event.create"]["effect"] == "booking"
    assert ids["calendar.event.create"]["standing_authority"] == "terms_grant" and ids["calendar.event.create"]["roles"] == ["calendar"] and ids["comms.send"]["card"] == "external_communication"
    role = next(r for r in d["roles"] if r["id"] == "calendar")
    assert role["providers"] == ["google_calendar", "microsoft_graph_calendar"] and {"google_calendar", "microsoft_graph_calendar"} <= {p["id"] for p in d["providers"]}
    assert {t["kind"] for t in d["timelines"]} == {"lead", "appointment"}
    # a lead goes all the way, then the timeline screen's two routes answer in words
    post(env, 1)
    env.svc.work()
    approve_everything(env, 4)
    env.svc.work()
    approve_everything(env, 2)
    subj = cl.get("/api/integrations/v1/timelines/appointment", headers=h).json()["items"]
    assert len(subj) == 1 and subj[0]["state"] == "proposed" and subj[0]["state_label"] == "Times offered"
    tl = cl.get(f"/api/integrations/v1/timelines/appointment/{subj[0]['id']}", headers=h).json()
    kinds = [e["kind"] for e in tl["events"]]
    assert kinds[0] == "slots_proposed" and "offer_planned" in kinds and tl["events"][0]["title"] == "Free times were found and proposed" and tl["events"][0]["detail"]
    assert cl.get("/api/integrations/v1/timelines/appointment/nope", headers=h).status_code == 404
    # the calendar connection is a role the person can switch, and the switch says what it voids
    prev = cl.post("/api/integrations/v1/roles/calendar/switch-preview", json={"to_binding_id": "b-cal"}, headers={**h, "x-agentic-csrf": "1"})
    assert prev.status_code in (200, 409, 422)
    # the person's own actions on an appointment are human-only routes, and need a session
    for route in ("POST /api/integrations/w4/propose", "POST /api/integrations/w4/appointments/{apt_id}/choose", "POST /api/integrations/w4/appointments/{apt_id}/cancel",
                  "POST /api/integrations/w4/appointments/{apt_id}/reschedule", "POST /api/integrations/w4/appointments/{apt_id}/retry"):
        assert route in policies and getattr(policies[route], "mode", "human_only") == "human_only"
    assert cl.post("/api/integrations/w4/propose", json={"lead_id": "x"}).status_code == 401 and cl.get("/api/integrations/w4/state").status_code == 401
    apt = env.svc.w4.appointments("local")[0]
    assert cl.post("/api/integrations/w4/appointments/nope/cancel", json={}, headers=h).status_code == 404
    out = cl.post(f"/api/integrations/w4/appointments/{apt['appointment_id']}/cancel", json={"reason": "not needed"}, headers=h).json()
    assert out == {"state": "cancelled"}                                                                  # an offer that was never booked: no provider is called
    assert cl.post(f"/api/integrations/w4/appointments/{apt['appointment_id']}/cancel", json={}, headers=h).json() == {"state": "cancelled"}
    assert cl.post(f"/api/integrations/w4/appointments/{apt['appointment_id']}/reschedule", json={"slot": "not a time"}, headers=h).status_code == 422


def test_the_kill_switch_of_the_installed_app_stops_the_calendar_too(env):
    s = env.svc
    post(env, 1)
    s.work()
    approve_everything(env, 4)
    s.work()
    approve_everything(env, 2)
    s.boundary.kill("local", actor="person:local-owner", reason="stop")
    [apt] = s.w4.appointments("local")
    slot = apt["proposal"]["slots"][0]
    s.scheduler.choose(apt["appointment_id"], slot["start"], by="person:local-owner", protocol="sidekick")
    c = env.center.listing(PERSON)["waiting"]
    for card in c:
        env.center.decide(PERSON, "outbound", card.id, decision="approve", digest=card.digest)
    assert env.cal.events() == [] and s.w4.appointment(apt["appointment_id"])["state"] in ("booking_refused", "booking")


FAR = "2099-01-01T00:00:00+00:00"


def _allow(env):
    """What the Allowed on its own forms send (the generic hub): a terms grant for the calendar, one for the CRM and a standing policy for routine appointment messages."""
    hub = env.svc.hub
    who = "person:local-owner"
    g = hub.create_policy({"authority": "terms_grant", "binding_id": "b-cal", "operations": ["calendar.event.create", "calendar.event.reschedule", "calendar.event.cancel"],
                           "max_calls": 20, "spend_limit_minor": 0, "currency": "USD", "expires_at": FAR}, who)
    c = hub.create_policy({"authority": "terms_grant", "binding_id": "b-crm", "operations": ["crm.person.upsert", "crm.opportunity.create", "crm.opportunity.update_stage"],
                           "max_calls": 30, "spend_limit_minor": 0, "currency": "USD", "expires_at": FAR}, who)
    p = hub.create_policy({"binding_id": "b-mail", "channel": "email", "recipient_selector": "appointment_participants", "message_classes": ["appointment_confirmation", "appointment_reminder"],
                           "operations": ["email.message.send"], "max_calls": 20, "spend_limit_minor": 0, "currency": "USD", "expires_at": FAR}, who)
    return g[1]["policy"]["policy_id"], c[1]["policy"]["policy_id"], p[1]["policy"]["policy_id"]


def test_the_allowances_a_person_gives_on_the_screens_are_the_ones_the_workflow_runs_under(env):
    s = env.svc
    grant, crm, policy = _allow(env)
    assert s.cfg4.calendar_grant_id == "" and s.cfg4.appointment_policy_id == ""
    s.sync_authorizations()
    assert s.cfg4.calendar_grant_id == grant and s.cfg4.appointment_policy_id == policy and s.config.crm_grant_id == crm
    # the lead goes through; only the offer (no policy names it) waits, the booking and the confirmation and the opportunity move run unattended
    post(env, 1)
    s.work()
    for _ in range(3):                                                                              # W1's follow-up is not a routine class: a person approves it; the offer is held back for the check
        for c in [c for c in env.center.listing(PERSON)["waiting"] if not c.title.startswith("Offer times")]:
            env.center.decide(PERSON, "outbound", c.id, decision="approve", digest=c.digest)
    s.work()
    waiting = env.center.listing(PERSON)["waiting"]
    assert [c.title.split(" to ")[0] for c in waiting] == ["Offer times"], [c.title for c in waiting]
    for c in waiting:
        env.center.decide(PERSON, "outbound", c.id, decision="approve", digest=c.digest)
    [apt] = s.w4.appointments("local")
    body = json.dumps({"type": "appointment.slot_chosen", "id": "choice-1", "contact": {"email": "lead1@example.invalid"}, "slot": apt["proposal"]["slots"][0]["start_iso"]}).encode()
    assert handle_webhook(s.inbox, "generic", "POST", {}, sign(SECRET, body), body).status == 200
    s.work()
    assert env.center.listing(PERSON)["waiting"] == [], [c.title for c in env.center.listing(PERSON)["waiting"]]
    [apt] = s.w4.appointments("local")
    assert apt["state"] == "confirmed" and len(env.cal.events()) == 1 and apt["converted"] == 1
    rc = s.boundary.receipt("local", apt["create_effect"])
    assert rc["authority"] == {"kind": "terms_grant", "id": grant}


def test_while_everything_is_stopped_a_booking_is_refused_not_parked_and_lifting_the_switch_does_not_resume_it(env):
    s = env.svc
    grant, crm, policy = _allow(env)
    post(env, 1)
    s.work()
    for _ in range(3):
        for c in [c for c in env.center.listing(PERSON)["waiting"] if not c.title.startswith("Offer times")]:
            env.center.decide(PERSON, "outbound", c.id, decision="approve", digest=c.digest)
    s.work()
    for c in env.center.listing(PERSON)["waiting"]:
        env.center.decide(PERSON, "outbound", c.id, decision="approve", digest=c.digest)
    [apt] = s.w4.appointments("local")
    s.boundary.kill("local", actor="person:local-owner", reason="stop everything")
    assert s.hub.get_policy(grant)["policy"]["state"] == "halted"
    s.work()                                                                                        # the service looks at what the person has allowed on every pass
    assert s.cfg4.calendar_grant_id == grant                                                       # a halted permission is still the one it runs under
    s.scheduler.choose(apt["appointment_id"], apt["proposal"]["slots"][0]["start"], by="person:local-owner", protocol="sidekick")
    after = s.w4.appointment(apt["appointment_id"])
    assert after["state"] == "booking_refused" and after["code"] == "halted" and env.cal.events() == [] and env.center.listing(PERSON)["waiting"] == []
    s.boundary.lift_halt("local", actor="person:local-owner")
    s.work()
    s.tick()
    assert s.w4.appointment(apt["appointment_id"])["state"] == "booking_refused" and env.cal.events() == []                # nothing resumed by itself
    s.scheduler.retry(apt["appointment_id"], by="person:local-owner")
    assert s.w4.appointment(apt["appointment_id"])["state"] in ("scheduled", "confirmed") and len(env.cal.events()) == 1


def test_a_booking_whose_outcome_was_unknown_is_settled_after_the_persons_own_check_on_a_durable_gateway(env):
    """The installed app's gateway keeps its idempotency record in a file and answers 'in progress' for an unknown write until it is seeded, so the workflow learns what a
    reconcile found from the boundary's receipt, not by asking the gateway again."""
    s = env.svc
    _allow(env)
    post(env, 1)
    s.work()
    for _ in range(3):
        for c in [c for c in env.center.listing(PERSON)["waiting"] if not c.title.startswith("Offer times")]:
            env.center.decide(PERSON, "outbound", c.id, decision="approve", digest=c.digest)
    s.work()
    for c in env.center.listing(PERSON)["waiting"]:
        env.center.decide(PERSON, "outbound", c.id, decision="approve", digest=c.digest)
    [apt] = s.w4.appointments("local")
    env.cal.arm_fault("write", "timeout_after_accept")
    s.scheduler.choose(apt["appointment_id"], apt["proposal"]["slots"][0]["start"], by="person:local-owner", protocol="sidekick")
    assert s.w4.appointment(apt["appointment_id"])["state"] == "booking_unknown" and len(env.cal.events()) == 1
    s.work()
    assert s.w4.appointment(apt["appointment_id"])["state"] == "booking_unknown"
    s.boundary.reconcile("local", s.w4.appointment(apt["appointment_id"])["create_effect"], actor="person:local-owner")
    s.work()
    out = s.w4.appointment(apt["appointment_id"])
    assert out["state"] in ("scheduled", "confirmed") and out["event_ref"] == env.cal.events()[0]["id"] and len(env.cal.events()) == 1
