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


class HttpWorld(World):
    """The same world with every adapter an ``HttpAdapter`` over the simulator's REST surface."""

    def _factory(self, provider):
        def make(b, cred):
            def handler(req: httpx.Request) -> httpx.Response:
                status, body = sim.handle_http(self.backend, req.method, req.url.raw_path.decode(), dict(req.headers), req.content)
                return httpx.Response(status, json=body)
            return HttpAdapter(self.mint, provider=provider, base_url="http://crm.sim.invalid", credential=cred, transport=httpx.MockTransport(handler))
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
    assert s.output["state"] == "sent" and [x["stage"] for x in w.backend.opportunities()] == ["WON"]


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
