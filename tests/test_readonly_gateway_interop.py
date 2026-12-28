"""Runnable host-side examples on disposable agent ports, with no upstream runtime."""
import json

import pytest

from agentic_os.agent_gateway.protocols.streamable import tool_name
from agentic_os.local_agents import disconnect_agent
from qualification.readonly_gateway import project_count
from tests.test_mas_agent_connect import INIT, connect, http, store_app  # noqa: F401


@pytest.fixture
def reader(store_app, connect):
    """One synthetic credential for both transports. Never use a real desktop profile."""
    issued = connect("Scoped read comparison", ["projects.read"], client="generic")
    try:
        yield issued["token"]
    finally:
        assert disconnect_agent(issued["agent"]["id"], env=store_app["env"])
        base = store_app["agent"] + "/api/agent-gateway"
        for path, body in (("/mcp-http", INIT), ("/capabilities/projects.list/invoke", {})):
            assert http(base + path, token=issued["token"], method="POST", body=body)[0] == 401


def _rpc(app, token, method, params, mid):
    message = {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}
    status, reply = http(app["mcp"], token=token, method="POST", body=message)
    assert status == 200 and reply["jsonrpc"] == "2.0" and reply["id"] == mid
    return reply["result"]


def _initialize(app, token):
    negotiated = _rpc(app, token, "initialize", INIT["params"], 1)
    assert negotiated["protocolVersion"] == INIT["params"]["protocolVersion"]
    assert "tools" in negotiated["capabilities"]
    notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert http(app["mcp"], token=token, method="POST", body=notification) == (202, None)


def test_scoped_catalog_and_project_read_match_over_both_transports(store_app, reader):
    base = store_app["agent"] + "/api/agent-gateway/capabilities"
    status, catalog = http(base, token=reader)
    assert status == 200
    capabilities = catalog["capabilities"]
    assert {c["name"] for c in capabilities} == {"projects.list", "projects.get_status"}
    assert all(c["side_effecting"] is False for c in capabilities)
    _initialize(store_app, reader)
    tools = _rpc(store_app, reader, "tools/list", {}, 2)["tools"]
    assert len(tools) == len(capabilities)
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)
    assert {t["name"]: t["inputSchema"] for t in tools} == {
        tool_name(c["name"]): c["input_schema"] for c in capabilities
    }
    status, rest = http(base + "/projects.list/invoke", token=reader, method="POST", body={})
    assert status == 200 and rest["status"] == "ok"
    for transport in ("rest", "mcp"):
        assert project_count(store_app["agent_port"], reader, transport=transport) == len(rest["output"])
    result = _rpc(store_app, reader, "tools/call", {"name": "projects_list", "arguments": {}}, 3)
    assert result["isError"] is False
    view = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == view
    assert view["status"] == "ok" and view["output"] == rest["output"]
    assert view["request_id"] and rest["request_id"] and view["request_id"] != rest["request_id"]
    for reply in (view, rest):
        assert reader not in json.dumps(reply)
        assert not {"evidence_refs", "audit_ref", "principal", "decision"} & reply.keys()


def test_no_escalation_or_identity_override_on_either_transport(store_app, reader):
    base = store_app["agent"] + "/api/agent-gateway/capabilities/"
    _initialize(store_app, reader)
    # Independent negative controls on both surfaces. A real client stops on first denial.
    cases = [
        ("missions.list", {}),
        ("missions.delegate_goal", {"goal": "synthetic"}),
        ("desktop.act", {}),
        ("terminal.execute", {}),
        ("projects.get_status", {"tenant": "other", "principal": "admin"}),
    ]
    for mid, (capability, arguments) in enumerate(cases, 2):
        status, reply = http(base + capability + "/invoke", token=reader, method="POST", body=arguments)
        assert status == 200 and reply["status"] in ("denied", "error") and "output" not in reply
        call = {"name": tool_name(capability), "arguments": arguments}
        result = _rpc(store_app, reader, "tools/call", call, mid)
        assert result["isError"] and "structuredContent" not in result


@pytest.mark.parametrize("transport", ["rest", "mcp"])
def test_comparison_refuses_broader_grants_and_revoked_tokens(store_app, connect, transport):
    issued = connect("Overbroad comparison", ["projects.read", "missions.read"], client="generic")
    try:
        with pytest.raises(PermissionError, match="unexpected"):
            project_count(store_app["agent_port"], issued["token"], transport=transport)
    finally:
        assert disconnect_agent(issued["agent"]["id"], env=store_app["env"])
    with pytest.raises(PermissionError):
        project_count(store_app["agent_port"], issued["token"], transport=transport)


@pytest.mark.parametrize("transport", ["rest", "mcp"])
def test_bad_hello_stops_before_any_bearer_or_other_transport(store_app, reader, monkeypatch, transport):
    from http.client import HTTPConnection
    from qualification import readonly_gateway

    sent = []
    original = HTTPConnection.request

    def observe(self, method, path, body=None, headers=None, **kwargs):
        sent.append((method, path.split("?")[0], "Authorization" in headers))
        return original(self, method, path, body, headers, **kwargs)

    monkeypatch.setattr(HTTPConnection, "request", observe)
    monkeypatch.setattr(readonly_gateway, "hello_proof", lambda *_: "different")
    with pytest.raises(PermissionError, match="identity"):
        project_count(store_app["agent_port"], reader, transport=transport)
    assert sent == [("GET", readonly_gateway.HELLO_PATH, False)]
