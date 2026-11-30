"""W4, calendar change notifications in the durable inbox: Google push-channel tokens and Microsoft Graph change notifications with the validation handshake.

FIXTURE-TESTED: the notifications are produced by ``integration.calendar_sim`` in the shapes the providers document (as remembered on 2026-11-30; not checked against
a live account). A notification here is a REASON TO LOOK, never state: what the worker does with one is tested in ``test_w4_workflow.py``.
"""
from __future__ import annotations

import json

import pytest

from agentic_os.integration.calendar_sim import CalendarSim, SimRejected
from agentic_os.integration.durable_inbox import DurableEventInbox
from agentic_os.integration.webhook_route import handle_webhook
from agentic_os.integration.webhook_verifiers import canonical_provider, provider_spec

G_TOKEN = "".join(["chan", "-", "token", "-", "0001"])
M_STATE = "".join(["client", "-", "state", "-", "0001"])
NOW = 1_800_000_000.0


@pytest.fixture
def inbox(tmp_path):
    return DurableEventInbox(str(tmp_path / "inbox.db"), secrets={"google_calendar": G_TOKEN, "microsoft_graph_calendar": M_STATE}, clock=lambda: NOW)


@pytest.fixture
def sim(tmp_path):
    return CalendarSim(str(tmp_path / "cal.db"), clock=lambda: NOW)


def post(inbox, provider, headers, body=b"", query=None):
    return handle_webhook(inbox, provider, "POST", query or {}, headers, body)


# ═══ Google Calendar ═══════════════════════════════════════════════════════════════════════════════
def test_a_google_channel_is_verified_by_its_token_and_the_sync_message_is_accepted(sim, inbox):
    ch = sim.google_watch(calendar="primary", address="https://hook.invalid/api/webhooks/google_calendar", token=G_TOKEN)
    h, body = sim.google_request(ch["id"], "sync")
    assert body == b"" and h["X-Goog-Message-Number"] == "1" and h["X-Goog-Resource-State"] == "sync"
    r = post(inbox, "google_calendar", h, body)
    assert r.status == 200 and r.body == {"status": "accepted"}
    ev = inbox.events[0]
    assert ev.event_id == f"{ch['id']}:1" and ev.event_type == "sync"
    assert "x-goog-channel-token" not in ev.headers and G_TOKEN not in json.dumps(ev.headers)        # the token is never stored
    assert ev.headers["x-goog-channel-id"] == ch["id"]


@pytest.mark.parametrize("breakage", ["wrong_token", "no_token", "bad_channel_id", "bad_state", "bad_number", "no_resource", "expired"])
def test_a_google_notification_that_is_not_ours_is_refused_and_leaves_no_row(sim, inbox, breakage):
    ch = sim.google_watch(calendar="primary", address="https://hook.invalid/x", token=G_TOKEN)
    h, body = sim.google_request(ch["id"], "exists", message_number=7)
    if breakage == "wrong_token":
        h["X-Goog-Channel-Token"] = G_TOKEN + "x"
    elif breakage == "no_token":
        del h["X-Goog-Channel-Token"]
    elif breakage == "bad_channel_id":
        h["X-Goog-Channel-ID"] = "<script>"
    elif breakage == "bad_state":
        h["X-Goog-Resource-State"] = "deleted"
    elif breakage == "bad_number":
        h["X-Goog-Message-Number"] = "-1"
    elif breakage == "no_resource":
        del h["X-Goog-Resource-ID"]
    elif breakage == "expired":
        h["X-Goog-Channel-Expiration"] = "Tue, 01 Jan 2019 00:00:00 GMT"
    r = post(inbox, "google_calendar", h, body)
    assert r.status == 401 and inbox.count() == 0, breakage


def test_a_google_channel_with_no_configured_token_accepts_nothing(sim, tmp_path):
    empty = DurableEventInbox(str(tmp_path / "e.db"), secrets={}, clock=lambda: NOW)
    ch = sim.google_watch(calendar="primary", address="https://hook.invalid/x", token="anything")
    h, body = sim.google_request(ch["id"], "exists")
    assert post(empty, "google_calendar", h, body).status == 503 and empty.count() == 0


def test_a_replayed_google_message_is_one_event_and_the_next_message_is_another(sim, inbox):
    ch = sim.google_watch(calendar="primary", address="https://hook.invalid/x", token=G_TOKEN)
    h, body = sim.google_request(ch["id"], "exists")
    assert post(inbox, "google_calendar", h, body).body == {"status": "accepted"}
    assert post(inbox, "google_calendar", h, body).body == {"status": "duplicate"}                         # a captured notification cannot be replayed into a second event
    h2, _ = sim.google_request(ch["id"], "exists")
    assert post(inbox, "google_calendar", h2, b"").body == {"status": "accepted"} and inbox.count() == 2


def test_a_change_in_the_calendar_produces_a_notification_the_inbox_accepts(sim, inbox):
    ch = sim.google_watch(calendar="primary", address="https://hook.invalid/x", token=G_TOKEN)
    sim.add_credential("k")
    sim.owner_books("primary", NOW + 86400, NOW + 88200, "Dentist")
    e = sim.insert(credential="k", calendar="primary", event_id="abcde12345", title="Ours", start=NOW + 90000, end=NOW + 91800)
    sim.delete(credential="k", calendar="primary", event_id=e["id"])
    sent = []
    n = sim.deliver_pending(lambda provider, h, b: sent.append((provider, post(inbox, provider, h, b).status)))
    assert n == 3 and [p for p, _ in sent] == ["google_calendar"] * 3 and {s for _, s in sent} == {200}
    assert [e.event_type for e in inbox.events] == ["exists", "exists", "not_exists"]
    assert len({e.event_id for e in inbox.events}) == 3 and ch["id"] in inbox.events[0].event_id


def test_a_google_body_is_never_parsed_and_an_oversized_one_is_refused_before_any_check(sim, inbox):
    ch = sim.google_watch(calendar="primary", address="https://hook.invalid/x", token=G_TOKEN)
    h, _ = sim.google_request(ch["id"], "exists")
    assert post(inbox, "google_calendar", h, b"{not json at all").status == 200
    assert post(inbox, "google_calendar", dict(h, **{"X-Goog-Message-Number": "99"}), b"x" * (64 * 1024 + 1)).status == 413


# ═══ Microsoft Graph ═══════════════════════════════════════════════════════════════════════════════
def _receiver(inbox):
    """What Graph's validation request meets: our route, which must answer 200 text/plain with exactly the token."""
    def deliver(url, token):
        r = handle_webhook(inbox, "microsoft_graph_calendar", "POST", {"validationToken": token}, {}, b"")
        return r.status, (r.body if r.content_type == "text/plain" else "")
    return deliver


def test_the_graph_validation_handshake_echoes_the_token_before_the_subscription_exists(sim, inbox):
    sub = sim.graph_subscribe(resource="me/events", notification_url="https://hook.invalid/api/webhooks/microsoft_graph_calendar", client_state=M_STATE,
                              lifecycle_url="https://hook.invalid/api/webhooks/microsoft_graph_calendar", deliver_validation=_receiver(inbox))
    assert sub["clientState"] == M_STATE and [c["kind"] for c in sim.channels()] == ["graph"]
    assert inbox.count() == 0                                                         # a validation request is not an event and is never stored


def test_a_receiver_that_does_not_echo_the_token_gets_no_subscription(sim):
    for answer in ((200, "something else"), (500, ""), (404, ""), (200, "")):
        with pytest.raises(SimRejected) as e:
            sim.graph_subscribe(resource="me/events", notification_url="https://hook.invalid/x", client_state=M_STATE, deliver_validation=lambda url, t, a=answer: a)
        assert e.value.status == 400
    assert sim.channels() == []


def test_validation_is_refused_for_an_unconfigured_provider_and_for_a_token_that_could_carry_markup(inbox, tmp_path):
    empty = DurableEventInbox(str(tmp_path / "e.db"), secrets={}, clock=lambda: NOW)
    assert handle_webhook(empty, "microsoft_graph_calendar", "POST", {"validationToken": "abc"}, {}, b"").status == 503
    for bad in ("<script>alert(1)</script>", 'a"b', "x" * 3000, "has space", "", "a&b"):
        assert handle_webhook(inbox, "microsoft_graph_calendar", "POST", {"validationToken": bad}, {}, b"").status == 400, bad
    ok = handle_webhook(inbox, "microsoft_graph_calendar", "POST", {"validationToken": "Validation%3a+Token-123"}, {}, b"")
    assert ok.status == 200 and ok.content_type == "text/plain" and ok.body == "Validation%3a+Token-123"
    assert handle_webhook(inbox, "microsoft_graph_calendar", "GET", {"validationToken": "abc"}, {}, b"").status == 405


def _graph(sim, inbox):
    sim.add_credential("k")
    sub = sim.graph_subscribe(resource="me/events", notification_url="https://hook.invalid/x", client_state=M_STATE, deliver_validation=_receiver(inbox))
    e = sim.insert(credential="k", calendar="primary", event_id="AAMk-1", title="Ours", start=NOW + 3600, end=NOW + 5400)
    return sub, e


def test_a_graph_notification_is_verified_by_its_client_state_in_every_item(sim, inbox):
    sub, e = _graph(sim, inbox)
    h, body = sim.graph_request(sub["id"], "created", e["id"])
    d = json.loads(body)
    assert d["value"][0]["clientState"] == M_STATE and d["value"][0]["resourceData"]["id"] == e["id"] and d["value"][0]["changeType"] == "created"
    assert post(inbox, "microsoft_graph_calendar", h, body).body == {"status": "accepted"}
    assert inbox.events[0].event_type == "created" and inbox.events[0].event_id.startswith("sha256:")
    # a wrong clientState, a missing one, or ONE wrong item among several: the whole delivery is refused
    for mutate in (lambda v: v[0].update(clientState="nope"), lambda v: v[0].pop("clientState"), lambda v: v.append(dict(v[0], clientState="forged")), lambda v: v[0].update(clientState=7)):
        d2 = json.loads(body)
        mutate(d2["value"])
        assert post(inbox, "microsoft_graph_calendar", h, json.dumps(d2).encode()).status == 401
    assert inbox.count() == 1


def test_graph_deliveries_that_are_not_notifications_or_are_rich_are_refused(sim, inbox):
    sub, e = _graph(sim, inbox)
    _, body = sim.graph_request(sub["id"], "updated", e["id"])
    for raw in (b"", b"not json", b"[]", json.dumps({"value": []}).encode(), json.dumps({"value": ["x"]}).encode(), json.dumps({"other": 1}).encode()):
        assert post(inbox, "microsoft_graph_calendar", {}, raw).status == 401, raw
    d = json.loads(body)
    d["value"][0]["encryptedContent"] = {"data": "x"}
    assert post(inbox, "microsoft_graph_calendar", {}, json.dumps(d).encode()).status == 401
    d = json.loads(body)
    d["validationTokens"] = ["eyJ..."]
    assert post(inbox, "microsoft_graph_calendar", {}, json.dumps(d).encode()).status == 401
    d = json.loads(body)
    d["value"] = d["value"] * 300
    assert post(inbox, "microsoft_graph_calendar", {}, json.dumps(d).encode()).status == 401
    assert inbox.count() == 0


def test_a_replayed_graph_delivery_is_one_event_and_a_lifecycle_notification_is_typed(sim, inbox):
    sub, e = _graph(sim, inbox)
    h, body = sim.graph_request(sub["id"], "updated", e["id"])
    assert post(inbox, "microsoft_graph_calendar", h, body).body == {"status": "accepted"}
    assert post(inbox, "microsoft_graph_calendar", h, body).body == {"status": "duplicate"}
    lh, lb = sim.graph_lifecycle_request(sub["id"], "reauthorizationRequired")
    assert post(inbox, "microsoft_graph_calendar", lh, lb).body == {"status": "accepted"}
    assert [x.event_type for x in inbox.events] == ["updated", "lifecycle:reauthorizationRequired"]


def test_a_change_in_the_graph_calendar_produces_notifications_with_the_clientstate(sim, inbox):
    sub, e = _graph(sim, inbox)
    sim.owner_books("primary", NOW + 7200, NOW + 9000, "Booked by the owner")
    seen = []
    sim.deliver_pending(lambda provider, h, b: seen.append((provider, post(inbox, provider, h, b).status)))
    assert seen and {p for p, _ in seen} == {"microsoft_graph_calendar"} and {s for _, s in seen} == {200}
    assert all(json.loads(x.body)["value"][0]["clientState"] == M_STATE for x in inbox.events)


def test_the_providers_are_in_the_table_with_their_aliases_and_the_route_answers_validation_as_text(tmp_path):
    assert canonical_provider("gcalendar") == "google_calendar" and canonical_provider("graph_calendar") == "microsoft_graph_calendar"
    assert provider_spec("google_calendar").validation is None and provider_spec("microsoft_graph_calendar").validation is not None
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from agentic_os.integration.webhook_route import mount
    app = fastapi.FastAPI()
    mount(app, DurableEventInbox(str(tmp_path / "r.db"), secrets={"microsoft_graph_calendar": M_STATE}, clock=lambda: NOW))
    c = TestClient(app)
    r = c.post("/api/webhooks/microsoft_graph_calendar?validationToken=Tok%20en%3D%3D")
    assert r.status_code == 400                                                       # a space is not a token character
    r = c.post("/api/webhooks/microsoft_graph_calendar?validationToken=Tok-en_123")
    assert r.status_code == 200 and r.text == "Tok-en_123" and r.headers["content-type"].startswith("text/plain") and r.headers["x-content-type-options"] == "nosniff"
    assert c.post("/api/webhooks/microsoft_graph_calendar", content=b"{}").status_code == 401


@pytest.mark.parametrize("provider", ["google_calendar", "microsoft_graph_calendar"])
def test_an_oversized_calendar_delivery_is_refused_before_any_check_and_unconfigured_accepts_nothing(inbox, tmp_path, provider, monkeypatch):
    from agentic_os.integration import webhook_verifiers as wv
    monkeypatch.setattr(inbox, "secret_for", lambda p: pytest.fail("a secret was read for an oversized body"))
    r = post(inbox, provider, {}, b"x" * (wv.PROVIDERS[provider].max_body + 1))
    assert r.status == 413 and inbox.count() == 0
    monkeypatch.undo()
    empty = DurableEventInbox(str(tmp_path / "none.db"), secrets={}, clock=lambda: NOW)
    assert post(empty, provider, {}, b"{}").status == 503 and empty.count() == 0


def test_the_graph_body_is_parsed_only_after_the_size_limit_and_never_stored_unverified(inbox):
    """Graph's proof of origin (clientState) is INSIDE the body, so the body must be read to be verified: bounded by the size limit, refused when it does not parse, and
    nothing is stored unless every item carries our clientState."""
    assert post(inbox, "microsoft_graph_calendar", {}, b"\xff\xfe not json").status == 401 and inbox.count() == 0
    ok = json.dumps({"value": [{"clientState": M_STATE, "changeType": "updated", "resourceData": {"id": "e1"}}]}).encode()
    assert post(inbox, "microsoft_graph_calendar", {}, ok).status == 200 and inbox.count() == 1
