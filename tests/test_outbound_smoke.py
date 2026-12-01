from __future__ import annotations

from agentic_os.agent_gateway.contracts import GatewayStatus
from tests.outbound_world import T, Clock, World


def test_a_call_waits_for_approval_then_sends_once(tmp_path):
    w = World(tmp_path)
    a = w.args("k-0001")
    r = w.send(a)
    assert r.status is GatewayStatus.PENDING_APPROVAL
    assert w.backend.messages() == []
    assert w.boundary.approvals.pending(T)[0]["card"]["consent"]["status"] == "granted"
    w.approve(a)
    r = w.send(a)
    assert r.status is GatewayStatus.OK, r
    assert r.output["state"] == "sent" and r.output["executed"] is True and r.output["authority"]["kind"] == "approval"
    assert len(w.backend.messages()) == 1
    r2 = w.send(a)                                           # the same key: replayed, never a second send
    assert len(w.backend.messages()) == 1
