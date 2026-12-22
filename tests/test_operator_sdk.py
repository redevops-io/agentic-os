"""Operator SDK + the mock→real bridge: missions driven over the actual HTTP /invoke path
(per-operator TestClients) and over the mission API, plus idempotency on the wire."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentic_os.mission.executor import Executor
from agentic_os.mission.operators import HTTPOperatorClient
from agentic_os.mission.operator_sdk import Operator, capability, LocalOperatorClient
from agentic_os.mission import pilots
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.service import build_mission_app
from agentic_os.mission.types import MissionState


# ─── SDK unit: dedupe + HTTP surface ─────────────────────────────────────────
def test_operator_invoke_dedupes_on_idempotency_key():
    op = Operator("x", [capability("x.do", lambda i: {"n": len(i)}, provides=["done"])])
    op.invoke("x.do", {"a": 1}, "k1")
    op.invoke("x.do", {"a": 1}, "k1")          # retry, same key
    assert len(op.calls) == 1                   # handler ran exactly once


def test_operator_router_serves_capabilities_and_invoke():
    op = pilots.build_pilot_operators()["agentic-billing"]
    app = FastAPI(); app.include_router(op.router())
    c = TestClient(app)
    caps = c.get("/capabilities").json()
    assert any(cap["name"] == "billing.create_subscription" for cap in caps["capabilities"])
    r1 = c.post("/invoke", json={"capability": "billing.create_subscription", "inputs": {}},
                headers={"Idempotency-Key": "idem-1"})
    r2 = c.post("/invoke", json={"capability": "billing.create_subscription", "inputs": {}},
                headers={"Idempotency-Key": "idem-1"})
    assert r1.json()["result"]["subscription_id"] == "sub_123"
    assert r1.json() == r2.json() and len(op.calls) == 1     # exactly-once over HTTP


# ─── mission end-to-end over the REAL HTTP operator path ─────────────────────
def _http_client_over_operators(operators: dict[str, Operator]) -> HTTPOperatorClient:
    """Each operator = its own FastAPI app + TestClient; a transport routes by base URL."""
    bases = {name: f"http://{name}" for name in operators}
    clients = {}
    for name, op in operators.items():
        app = FastAPI(); app.include_router(op.router())
        clients[f"http://{name}"] = TestClient(app)

    def transport(url, body, headers, timeout):
        base = next(b for b in clients if url.startswith(b))
        resp = clients[base].post(url[len(base):], json=body, headers=headers)
        return resp.json()

    return HTTPOperatorClient(bases, transport=transport)


def test_onboarding_mission_over_http_invoke_path():
    operators = pilots.build_pilot_operators()
    registry = pilots.build_pilot_registry(operators)
    rt = MissionRuntime(registry, Executor(_http_client_over_operators(operators)))
    m = rt.create_mission("Onboard a new customer", policy_refs=pilots.PILOT_GRANTS,
                          template="onboarding")
    rt.run(m.id)
    assert m.state == MissionState.WAITING_HUMAN               # parked at the compliance gate
    rt.approve(m.id, rt.repo.pending_human(m.id)["node_id"], "approve")
    assert rt._missions[m.id].state == MissionState.SUCCEEDED
    world = rt._world(m.id).snapshot()
    assert {"subscription", "onboarding_sent", "revenue_recorded", "consent_filed"} <= set(world)


# ─── mission API end-to-end (control-plane mount) ────────────────────────────
def test_mission_api_end_to_end(monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", "t")
    c = TestClient(build_mission_app(), headers={"Authorization": "Bearer t"})
    caps = c.get("/capabilities").json()["capabilities"]
    assert any(x["name"] == "compliance.file_consent" for x in caps)
    # discovery by need
    match = c.get("/capabilities", params={"need": "send a welcome message to the customer"}).json()
    assert match["matches"][0]["operator"] == "agentic-support"

    import json
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", "acme=requester")
    grants = ["billing:write", "support:write", "books:write", "compliance:write"]
    monkeypatch.setenv("AGENTIC_OS_TENANT_LIMITS", json.dumps({"acme": {"policy_refs": grants}}))
    created = c.post("/missions", headers={"Authorization": "Bearer requester"}, json={"goal": "Onboard a new customer",
                                        "template": "onboarding", "policy_refs": ["billing:write", "support:write", "books:write", "compliance:write"]}).json()
    mid = created["id"]
    assert created["state"] == "waiting_human"
    node_id = created["pending_human"]["node_id"]

    done = c.post(f"/missions/{mid}/approve", json={"node_id": node_id, "decision": "approve"}).json()
    assert done["state"] == "succeeded"
    explain = c.get(f"/missions/{mid}/explain").json()
    assert explain["state"] == "succeeded" and len(explain["steps"]) >= 4


def test_invoke_wraps_only_non_side_effecting_result_under_declared_output_key():
    """Read-back contract (N4): compatibility markers are only synthesized for read tools.

    Consequential capabilities must return their declared output keys as real handler/read-back facts;
    otherwise the Mission verifier can reject them instead of trusting an SDK-minted success marker.
    A result that already carries the key is untouched."""
    op = Operator("acct", [
        capability("acct.refund", lambda i: {"status": "staged", "amount": 10},
                   provides=["refund_staged"], outputs={"refund_staged": "the staged refund"},
                   side_effecting=True),
        capability("acct.read", lambda i: {"refund_staged": True, "extra": 1},
                   provides=["refund_staged"], outputs={"refund_staged": "already present"}),
    ])
    write_result = op.invoke("acct.refund", {})
    assert "refund_staged" not in write_result                   # no marker for consequential writes
    assert write_result["status"] == "staged" and write_result["amount"] == 10
    untouched = op.invoke("acct.read", {})
    assert untouched == {"refund_staged": True, "extra": 1}      # key already present → not touched


def test_invoke_does_not_wrap_an_empty_result():
    """An EMPTY result is left empty so a handler that produced nothing still FAILS read-back (N4):
    wrapping {} under the declared key would make the syntactic verifier vacuous."""
    op = Operator("ref", [capability("ref.badwrite", lambda i: {},
                                     provides=["result"], outputs={"result": "str"}, side_effecting=True)])
    assert op.invoke("ref.badwrite", {}) == {}                   # not wrapped → "result" absent → verifier rejects


def test_invoke_does_not_mint_a_marker_for_a_failed_result():
    """A FAILED side effect must not be minted into `{key: True}` and read back as success. A handler that
    returns a non-empty error result (a LAPI 403, `executed: False`, a failure status) keeps its declared
    output key ABSENT, so the Mission verifier rejects — closing the 'verification always satisfied' hole."""
    op = Operator("sec", [
        capability("sec.block", lambda i: {"error": "lapi 403", "executed": False},
                   provides=["ip_blocked"], outputs={"ip_blocked": "the ban"}, side_effecting=True),
        capability("bill.refund", lambda i: {"executed": False, "error": "invoice not found"},
                   provides=["refunded"], outputs={"refunded": "cents"}, side_effecting=True),
        capability("op.denied", lambda i: {"status": "denied", "reason": "no grant"},
                   provides=["done"], outputs={"done": "bool"}, side_effecting=True),
    ])
    assert "ip_blocked" not in op.invoke("sec.block", {})        # 403 no longer reads back as a ban
    assert "refunded" not in op.invoke("bill.refund", {})        # failed refund never asserts an amount
    assert "done" not in op.invoke("op.denied", {})              # denied call never asserts completion
    # A non-terminal side-effecting state (e.g. "staged") must still return a real declared output fact
    # from the handler/read-back path; the SDK must not mint one on its behalf.
    op2 = Operator("ok", [capability("ok.stage", lambda i: {"status": "staged", "amount": 10},
                          provides=["staged"], outputs={"staged": "x"}, side_effecting=True)])
    staged = op2.invoke("ok.stage", {})
    assert "staged" not in staged
    assert staged["status"] == "staged"


def test_http_invoke_strips_a_forged_approval_marker():
    """The open HTTP /invoke is the untrusted 'try' surface: a direct caller must NOT be able to forge
    `_approval` to drive a consequential handler. The marker is stripped on the wire, so an external
    `{"_approval": true}` stages / stays pending — while the in-process (trusted) invoke the co-located
    runtime uses still executes on a real runtime-delivered approval."""
    def _refund(inputs):           # mirrors the real apps: execute only on an approval, else stage
        return {"status": "done", "executed": True} if inputs.get("_approval") else {"status": "pending_approval"}
    op = Operator("bill", [capability("bill.refund", _refund, provides=["refund"],
                                      outputs={"refund": "r"}, side_effecting=True)])
    app = FastAPI(); app.include_router(op.router()); client = TestClient(app)

    forged = client.post("/invoke", json={"capability": "bill.refund",
                                          "inputs": {"_approval": True, "amount": 999}}).json()["result"]
    assert forged["status"] == "pending_approval"                # forged approval stripped → no execution
    assert "executed" not in forged
    # the trusted in-process path (what a co-located runtime uses) still executes on a real approval
    assert op.invoke("bill.refund", {"_approval": {"approved": True}})["executed"] is True


def test_idempotency_key_scoped_to_capability_and_inputs():
    op = Operator("o", [capability("a", lambda i: {"v": i.get("x")}), capability("b", lambda i: {"w": 1})])
    assert op.invoke("a", {"x": 1}, "k") == {"v": 1}
    assert op.invoke("a", {"x": 1}, "k") == {"v": 1} and len(op.calls) == 1     # identical retry dedupes
    assert op.invoke("a", {"x": 2}, "k") == {"v": 2}                             # different inputs
    assert op.invoke("b", {"x": 1}, "k") == {"w": 1}                             # different capability
    assert len(op.calls) == 3


def test_approved_retry_is_not_served_the_cached_staged_result():
    op = Operator("o", [capability("a", lambda i: {"done": True} if i.get("_approval") else {"staged": True})])
    assert op.invoke("a", {"x": 1}, "k") == {"staged": True}
    assert op.invoke("a", {"x": 1, "_approval": {"approved": True}}, "k") == {"done": True}


# ── /invoke authentication ────────────────────────────────────────────────────────────────────────────────────
def _auth_client(monkeypatch, **env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agentic_os.mission.operator_sdk import Operator
    for k in ("AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_TENANT_TOKENS", "AGENTIC_OS_APPROVER_TOKENS",
              "AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    op = Operator("authop", [capability("t.ping", lambda i: {"pong": True}, provides=["pong"])])
    app = FastAPI()
    app.include_router(op.router())
    return TestClient(app)


_PING = {"capability": "t.ping", "inputs": {}}


def test_invoke_allowed_with_valid_bearer(monkeypatch):
    c = _auth_client(monkeypatch, AGENTIC_OS_CONTROL_TOKEN="s3cret-token")
    r = c.post("/invoke", json=_PING, headers={"Authorization": "Bearer s3cret-token"})
    assert r.status_code == 200 and r.json()["result"]["pong"] is True


def test_invoke_allowed_with_tenant_token(monkeypatch):
    c = _auth_client(monkeypatch, AGENTIC_OS_TENANT_TOKENS="acme=tenant-tok")
    assert c.post("/invoke", json=_PING, headers={"Authorization": "Bearer tenant-tok"}).status_code == 200


def test_invoke_denied_missing_or_wrong_credential(monkeypatch):
    c = _auth_client(monkeypatch, AGENTIC_OS_CONTROL_TOKEN="s3cret-token")
    assert c.post("/invoke", json=_PING).status_code == 401
    assert c.post("/invoke", json=_PING, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_invoke_denied_for_approver_credential(monkeypatch):
    c = _auth_client(monkeypatch, AGENTIC_OS_CONTROL_TOKEN="s3cret-token", AGENTIC_OS_APPROVER_TOKENS="acme=appr-tok")
    assert c.post("/invoke", json=_PING, headers={"Authorization": "Bearer appr-tok"}).status_code == 403


def test_invoke_fails_closed_without_configuration(monkeypatch):
    c = _auth_client(monkeypatch)
    assert c.post("/invoke", json=_PING).status_code == 503


def test_invoke_dev_flag_opens_only_when_no_credential_configured(monkeypatch):
    c = _auth_client(monkeypatch, AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS="1")
    assert c.post("/invoke", json=_PING).status_code == 200
    c = _auth_client(monkeypatch, AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS="1", AGENTIC_OS_CONTROL_TOKEN="s3cret-token")
    assert c.post("/invoke", json=_PING).status_code == 401


def test_runtime_http_client_sends_the_control_token(monkeypatch):
    from agentic_os.mission.operators import HTTPOperatorClient
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", "s3cret-token")
    seen = {}
    HTTPOperatorClient({"op": "http://op"}, transport=lambda u, b, h, t: seen.update(h=h) or {"result": {}}
                       ).invoke("op", "t.ping", {}, "k")
    assert seen["h"]["Authorization"] == "Bearer s3cret-token"


# ── tenant derived from the authenticated credential ──────────────────────────────────────────────────────────
def _tenant_client(monkeypatch, **env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agentic_os.mission.operator_sdk import Operator
    for k in ("AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_TENANT_TOKENS", "AGENTIC_OS_APPROVER_TOKENS",
              "AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    op = Operator("tenop", [capability("t.echo", lambda i: {"tenant": i.get("_tenant")}, provides=["tenant"])])
    app = FastAPI()
    app.include_router(op.router())
    return TestClient(app)


def _echo(c, tok, **inputs):
    h = {"Authorization": f"Bearer {tok}"} if tok else {}
    return c.post("/invoke", json={"capability": "t.echo", "inputs": inputs, "idempotency_key": "k"}, headers=h)


def test_tenant_token_supplies_tenant_and_rejects_a_different_body_tenant(monkeypatch):
    c = _tenant_client(monkeypatch, AGENTIC_OS_TENANT_TOKENS="a=tok-a,b=tok-b")
    assert _echo(c, "tok-a").json()["result"]["tenant"] == "a"
    assert _echo(c, "tok-a", _tenant="a").json()["result"]["tenant"] == "a"
    assert _echo(c, "tok-a", _tenant="b").status_code == 403


def test_tenant_tokens_do_not_share_idempotent_results(monkeypatch):
    c = _tenant_client(monkeypatch, AGENTIC_OS_TENANT_TOKENS="a=tok-a,b=tok-b")
    assert _echo(c, "tok-a").json()["result"]["tenant"] == "a"
    assert _echo(c, "tok-b").json()["result"]["tenant"] == "b"


def test_admin_token_keeps_body_tenant(monkeypatch):
    c = _tenant_client(monkeypatch, AGENTIC_OS_CONTROL_TOKEN="adm", AGENTIC_OS_TENANT_TOKENS="a=tok-a")
    assert _echo(c, "adm", _tenant="b").json()["result"]["tenant"] == "b"
    assert _echo(c, "adm").json()["result"]["tenant"] is None


def test_anonymous_dev_keeps_body_tenant(monkeypatch):
    c = _tenant_client(monkeypatch, AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS="1")
    assert _echo(c, None, _tenant="b").json()["result"]["tenant"] == "b"
