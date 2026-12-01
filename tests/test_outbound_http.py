"""The HTTP adapter against the simulator's Twenty-shaped REST surface and message endpoint (in process through ``httpx.MockTransport``, and once over a loopback
socket), the outcome rules for the answers a provider can give, and a scan that no credential reaches a receipt, an audit row, a card or the outbox.

FIXTURE-TESTED (simulator). Nothing leaves the host.
"""
from __future__ import annotations

import json
import sqlite3

import httpx
import pytest

from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.integration import sim
from agentic_os.integration.adapters import HttpAdapter
from tests.outbound_world import T, World, chat_args, chat_policy, crm_grant


def _handler(w):
    def handler(req: httpx.Request) -> httpx.Response:
        status, body = sim.handle_http(w.backend, req.method, req.url.raw_path.decode(), dict(req.headers), req.content)
        return httpx.Response(status, json=body, headers={"retry-after": str(body.get("retry_after", 1))} if status == 429 else {})
    return handler


class HttpWorld(World):
    """The same world with every adapter an ``HttpAdapter`` over the simulator's REST surface."""

    def _factory(self, provider):
        def make(b, cred):
            return HttpAdapter(self.mint, provider=provider, base_url="http://crm.sim.invalid", credential=cred, transport=httpx.MockTransport(_handler(self)))
        return make


@pytest.fixture
def w(tmp_path):
    return HttpWorld(tmp_path / "w")


def crm_args(key, email="a@example.invalid", **kw):
    return dict(binding_id="b-crm", email=email, first="A", last="B", idempotency_key=key, **kw)


def test_the_crm_operations_over_http_create_one_person_one_opportunity_and_move_its_stage(w):
    g = crm_grant(w)
    p = w.call("crm.person.upsert", crm_args("k-http-p", grant_id=g))
    assert p.output["state"] == "sent"
    p2 = w.call("crm.person.upsert", crm_args("k-http-p2", grant_id=g))                  # a second request for the same email: the same person, never a second
    assert p2.output["provider_ref"] == p.output["provider_ref"] and len(w.backend.people()) == 1
    o = w.call("crm.opportunity.create", dict(binding_id="b-crm", person_ref=p.output["provider_ref"], name="Enquiry", idempotency_key="k-http-o", grant_id=g))
    s = w.call("crm.opportunity.update_stage", dict(binding_id="b-crm", opportunity_ref=o.output["provider_ref"], stage="WON", idempotency_key="k-http-s", grant_id=g))
    assert s.output["state"] == "sent" and [x["stage"] for x in w.backend.opportunities()] == ["CUSTOMER"]   # W1's WON is Twenty's CUSTOMER (the adapter's stage map; a real Twenty answers 400 to WON)


def test_a_gateway_timeout_from_the_provider_is_an_unknown_outcome_and_the_lookup_finds_the_record(w):
    g = crm_grant(w)
    w.backend.arm_fault("crm", "timeout_after_accept")
    r = w.call("crm.person.upsert", crm_args("k-http-t", grant_id=g))
    assert r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:") and len(w.backend.people()) == 1
    assert w.call("crm.person.upsert", crm_args("k-http-t", grant_id=g)).status is GatewayStatus.ERROR and len(w.backend.people()) == 1
    assert w.boundary.reconcile(T, w.eid(crm_args("k-http-t")))["state"] == "confirmed"


def test_a_5xx_after_the_work_is_unknown_and_a_4xx_is_a_definite_refusal(w):
    g = crm_grant(w)
    w.backend.arm_fault("crm", "server_error_after_accept")
    assert w.call("crm.person.upsert", crm_args("k-http-5", "x@example.invalid", grant_id=g)).error.startswith("outcome_unknown:")
    w.backend.arm_fault("crm", "reject")
    r = w.call("crm.person.upsert", crm_args("k-http-4", "y@example.invalid", grant_id=g))
    assert r.output["state"] == "failed" and r.output["code"] == "rejected"
    assert [p["emails"]["primaryEmail"] for p in w.backend.people()] == ["x@example.invalid"]


def test_an_unreachable_provider_is_a_definite_failure_because_the_request_never_left(w):
    g = crm_grant(w)
    w.adapters["twenty"] = lambda b, cred: HttpAdapter(w.mint, provider="twenty", base_url="http://127.0.0.1:1", credential=cred, timeout=0.5)
    w.boundary.adapters = w.adapters
    r = w.call("crm.person.upsert", crm_args("k-http-down", grant_id=g))
    assert r.output["state"] == "failed" and r.output["code"] == "rejected" and w.backend.people() == []


def test_a_message_over_http_carries_the_idempotency_token_and_is_looked_up_by_it(w):
    chat_policy(w, "pc")
    a = chat_args(w, "k-http-m", grant_id="pc")
    w.backend.arm_fault("messages", "timeout_after_accept")
    assert w.send(a).error.startswith("outcome_unknown:")
    assert w.boundary.reconcile(T, w.eid(a))["state"] == "confirmed"
    assert {m["token"] for m in w.backend.messages()} == {"aos-" + w.eid(a)[:40]}


def test_the_simulator_over_a_loopback_socket(tmp_path):
    backend = sim.SimBackend(str(tmp_path / "s.db"))
    backend.add_credential("k", "k")
    srv, th = sim.serve(backend)
    try:
        host, port = srv.server_address[:2]
        assert host == "127.0.0.1"
        c = httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"Authorization": "Bearer k"})
        r = c.post("/rest/people", json={"name": {"firstName": "A", "lastName": "B"}, "emails": {"primaryEmail": "z@example.invalid"}}, headers={"Idempotency-Key": "t1"})
        assert r.status_code == 201
        assert c.get("/rest/people", params={"filter": "emails.primaryEmail[eq]:z@example.invalid"}).json()["data"]["people"][0]["id"] == r.json()["data"]["createPerson"]["id"]
        assert httpx.post(f"http://127.0.0.1:{port}/v1/messages", json={"to": "q"}, headers={"Authorization": "Bearer revoked"}).status_code == 401
    finally:
        srv.shutdown()
    with pytest.raises(ValueError):
        sim.serve(backend, host="0.0.0.0")                                   # loopback only


def test_no_credential_value_reaches_a_receipt_an_audit_row_a_card_or_the_outbox(tmp_path):
    w = World(tmp_path / "w")
    chat_policy(w, "pc")
    a = chat_args(w, "k-secret", grant_id="pc")
    r = w.send(a)
    w.send(w.args("k-secret-2"))
    w.boundary.reconcile(T, w.eid(a))
    blob = json.dumps([w.receipt(a), r.output, w.approvals.audit_rows(T), w.approvals.pending(T)], default=str)
    for dbname in ("outbox.db", "outbound.db", "consent.db", "bindings.db", "standing.db"):
        con = sqlite3.connect(f"{w.root}/{dbname}")
        for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            blob += json.dumps(con.execute(f"SELECT * FROM {name}").fetchall(), default=str)
    for secret in ("sim-key-mail", "sim-key-chat", "sim-key-crm"):
        assert secret not in blob, secret


# ── what a real Twenty v2.54.0 did that the first simulator did not (real-service tier, 2026-11-30; docs/integrations/REAL_SERVICE_TIER.md) ──
def _rest(w):
    def go(method, path, body=None, key="sim-key-crm", params=None):
        h = {"authorization": f"Bearer {key}"} if key else {}
        target = path + ("?" + "&".join(f"{k}={v}" for k, v in params.items()) if params else "")
        return sim.handle_http(w.backend, method, target, h, json.dumps(body).encode() if body is not None else b"")
    return go


def test_the_simulated_twenty_refuses_what_a_real_one_refused(w):
    rest = _rest(w)
    s, b = rest("POST", "/rest/people", {"name": {"firstName": "A", "lastName": "B"}, "emails": {"primaryEmail": "a@example.invalid"}, "source": "newsletter"})
    assert s == 400 and "doesn't have any \"source\" field" in b["messages"][0]                       # the stock person has no source field
    assert rest("POST", "/rest/people", {"emails": {"primaryEmail": "Dup@Example.invalid"}})[0] == 201
    s, b = rest("POST", "/rest/people", {"emails": {"primaryEmail": "dup@example.invalid"}})
    assert s == 400 and "duplicate entry" in b["messages"][0] and len(w.backend.people()) == 1             # unique, ignoring case
    pid = rest("GET", "/rest/people")[1]["data"]["people"][0]["id"]
    s, b = rest("POST", "/rest/opportunities", {"name": "x", "stage": "WON", "pointOfContactId": pid})
    assert s == 400 and "Valid values are: NEW, SCREENING, MEETING, PROPOSAL, CUSTOMER" in b["messages"][0]
    assert rest("PATCH", "/rest/opportunities/nope", {"stage": "MEETING"}) == (404, {"statusCode": 404, "error": "NotFoundException", "messages": ["Record not found"]})
    assert rest("GET", "/rest/people", key="not-a-key")[0] == 401 and rest("GET", "/rest/people", key="")[0] == 403
    assert len(rest("GET", "/rest/people", params={"filter": "emails.primaryEmail[eq]:DUP@example.invalid"})[1]["data"]["people"]) == 0          # eq is exact
    assert len(rest("GET", "/rest/people", params={"filter": "emails.primaryEmail[ilike]:DUP@example.invalid"})[1]["data"]["people"]) == 1       # ilike is not


def test_the_adapter_maps_stages_resolves_a_duplicate_and_does_not_send_a_source(w):
    g = crm_grant(w)
    a = w.call("crm.person.upsert", crm_args("k-real-1", "Mixed.Case@Example.invalid", grant_id=g, source="newsletter"))
    b = w.call("crm.person.upsert", crm_args("k-real-2", "mixed.case@example.invalid", grant_id=g))                     # the same person written in another case
    assert a.output["state"] == b.output["state"] == "sent" and a.output["provider_ref"] == b.output["provider_ref"] and len(w.backend.people()) == 1
    o = w.call("crm.opportunity.create", dict(binding_id="b-crm", person_ref=a.output["provider_ref"], name="Enquiry", stage="NEW", idempotency_key="k-real-o", grant_id=g))
    for key, logical, held in (("k-s1", "ENGAGED", "SCREENING"), ("k-s2", "MEETING", "MEETING"), ("k-s3", "WON", "CUSTOMER")):
        r = w.call("crm.opportunity.update_stage", dict(binding_id="b-crm", opportunity_ref=o.output["provider_ref"], stage=logical, idempotency_key=key, grant_id=g))
        assert r.output["state"] == "sent" and w.backend.opportunities()[0]["stage"] == held
    r = w.call("crm.opportunity.update_stage", dict(binding_id="b-crm", opportunity_ref=o.output["provider_ref"], stage="LOST", idempotency_key="k-s4", grant_id=g))
    assert r.output["state"] == "failed" and w.backend.opportunities()[0]["stage"] == "CUSTOMER"                         # no equivalent: refused before any request


def test_a_429_is_waited_out_and_repeated_and_never_counted_as_done(w):
    g = crm_grant(w)
    waits = []
    w.adapters["twenty"] = lambda b, cred: HttpAdapter(w.mint, provider="twenty", base_url="http://crm.sim.invalid", credential=cred, sleep=waits.append,
                                                       transport=httpx.MockTransport(_handler(w)))
    w.boundary.adapters = w.adapters
    w.backend.arm_fault("crm_http", "rate_limited", 2)
    r = w.call("crm.person.upsert", crm_args("k-429", grant_id=g))
    assert r.output["state"] == "sent" and len(w.backend.people()) == 1 and waits == [1.0, 1.0]
    w.backend.arm_fault("crm_http", "rate_limited", 50)                                                                    # never lets up: a definite refusal, nothing created
    r = w.call("crm.person.upsert", crm_args("k-429b", "other@example.invalid", grant_id=g))
    assert r.output["state"] == "failed" and r.output["code"] == "rejected" and len(w.backend.people()) == 1
