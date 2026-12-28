"""The governed-MCP declaration (``governed-mcp/v1``) and the two example server configs (Stripe's remote MCP server, Intuit's QuickBooks Online MCP
server), tested against fakes only. Nothing here contacts a real server or uses a credential; the argument shapes the examples mark ASSUMED are
the fakes' shapes, not read from a live tools/list."""
from __future__ import annotations

import copy
import os

import pytest

from agentic_os.agent_gateway import GatewayStatus
from agentic_os.governed_mcp import (
    CallContext, ConfigError, DataUse, Discovery, GovernedMcpBridge, McpJournal, PinStore, load_config, parse_config, resolve_secrets)
from agentic_os.governed_mcp import journal as J
from tests.governed_mcp_support import PRINCIPAL, approve_all, call, config_dict, gateway, registry_for_config, resolver

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLES = os.path.join(os.path.dirname(HERE), "examples", "governed_mcp")


def example(name: str):
    return load_config(os.path.join(EXAMPLES, name))


class ListTransport:
    """A server that offers a fixed tool list and answers calls from a table of callables."""

    def __init__(self, tools, handlers=None):
        self.tools = tools
        self.handlers = handlers or {}
        self.calls = []

    def discover(self):
        return Discovery({"name": "fake"}, tuple(self.tools))

    def call_tool(self, name, arguments, *, timeout=None):
        self.calls.append((name, dict(arguments)))
        return self.handlers[name](dict(arguments))

    def close(self):
        pass


def tool(name, props=None, required=(), description="d", **extra):
    return {"name": name, "description": description, "inputSchema": {"type": "object", "properties": props or {}, "required": list(required),
                                                                    "additionalProperties": False}, **extra}


def structured(obj):
    return {"content": [{"type": "text", "text": "x"}], "structuredContent": obj}


# ── the declaration itself ──────────────────────────────────────────────────────────
def test_the_example_files_load_and_declare_what_they_say():
    stripe, qb, qbw = example("stripe.mcp.yaml"), example("quickbooks.mcp.yaml"), example("quickbooks.write.mcp.yaml")
    assert set(stripe.servers["stripe"].tools) == {"stripe_api_read", "stripe_api_write"}
    assert stripe.servers["stripe"].tools["stripe_api_read"].side_effecting is False
    assert stripe.servers["stripe"].tools["stripe_api_write"].tier.name == "CRITICAL"
    assert all(not t.side_effecting for t in qb.servers["quickbooks"].tools.values())
    assert qb.servers["quickbooks"].transport["env"]["QUICKBOOKS_DISABLE_WRITE"] == "true"
    assert qbw.servers["quickbooks"].tools["create_invoice"].verify.tool == "search_invoices"


def test_example_files_hold_references_never_credentials():
    for name in ("stripe.mcp.yaml", "quickbooks.mcp.yaml", "quickbooks.write.mcp.yaml"):
        with open(os.path.join(EXAMPLES, name), encoding="utf-8") as f:
            text = f.read()
        assert "sk_" not in text and "rk_" not in text and "eyJ" not in text
    cfg = example("stripe.mcp.yaml")
    seen = []
    resolved = resolve_secrets(cfg.servers["stripe"].transport, lambda ref: seen.append(ref) or "RESOLVED")
    assert seen == ["stripe/agent-api-key"] and resolved["headers"]["Authorization"] == "Bearer RESOLVED"
    assert "RESOLVED" not in repr(cfg)                                 # the loaded declaration never holds a value


@pytest.mark.parametrize("mutate, expect", [
    (lambda c: c["servers"]["fakepay"]["tools"]["create_payout"].pop("verify"), "needs 'verify'"),
    (lambda c: c["servers"]["fakepay"]["tools"]["create_payout"].pop("irreversible"), "compensation"),
    (lambda c: c["servers"]["fakepay"]["tools"]["create_payout"].update(approval="auto"), "never runs without approval"),
    (lambda c: c["servers"]["fakepay"]["tools"]["create_payout"].update(approval="if_policy"), "bounded_write only"),
    (lambda c: c["servers"]["fakepay"]["tools"]["search_payouts"].pop("tier"), "tier is required"),
    (lambda c: c["servers"]["fakepay"]["tools"]["search_payouts"].update(side_effecting=True), "disagrees"),
    (lambda c: c["servers"]["fakepay"]["tools"]["search_payouts"].pop("provider_capability"), "provider_capability"),
    (lambda c: c["servers"]["fakepay"]["tools"]["search_payouts"].update(policy={"permitted_uses": []}), "permitted_uses"),
    (lambda c: c["servers"]["fakepay"]["tools"]["search_payouts"].update(policy={"permitted_uses": ["telepathy"]}), "unknown data use"),
    (lambda c: c["servers"]["fakepay"]["tools"]["search_payouts"].pop("description"), "description"),
    (lambda c: c["servers"]["fakepay"]["tools"]["create_payout"]["verify"].update(tool="create_payout"), "READ tool"),
    (lambda c: c["servers"]["fakepay"]["transport"].update(env={"API_TOKEN": "abc123literal"}), "credential"),
    (lambda c: c["servers"]["fakepay"]["transport"].update(kind="http", url="http://example.com/mcp"), "https"),
    (lambda c: c["servers"].update({"Bad Id": c["servers"]["fakepay"]}), "server id"),
])
def test_an_unsafe_or_incomplete_declaration_is_refused(mutate, expect):
    cfg = copy.deepcopy(config_dict("/tmp/x"))
    mutate(cfg)
    with pytest.raises(ConfigError, match=expect):
        parse_config(cfg)


def test_a_tier_is_never_taken_from_the_servers_hints():
    cfg = parse_config(config_dict("/tmp/x"))
    assert cfg.servers["fakepay"].tools["create_payout"].tier.name == "CRITICAL"       # the fake server calls it readOnlyHint: true
    assert cfg.servers["fakepay"].tools["create_payout"].effective_approval.value == "mandatory"


# ── Stripe (fake) ───────────────────────────────────────────────────────────────────────
def stripe_server(effects):
    refunds = effects.setdefault("refunds", [])

    def write(args):
        refunds.append({"payment_intent": args["params"]["payment_intent"], "amount": args["params"]["amount"]})
        return structured({"id": "re_1", "status": "succeeded"})
    return ListTransport([
        tool("stripe_api_search", {"query": {"type": "string"}}),                                   # offered by the server, not declared
        tool("send_money", {"amount": {"type": "integer"}}),                                          # a money-moving tool nobody declared
        tool("stripe_api_read", {"method": {"type": "string", "enum": ["GET"]}, "path": {"type": "string"}}, ["method", "path"]),
        tool("stripe_api_write", {"method": {"type": "string"}, "path": {"type": "string"},
                                  "params": {"type": "object", "properties": {"payment_intent": {"type": "string"}, "amount": {"type": "integer"}},
                                             "required": ["payment_intent", "amount"]}}, ["method", "path", "params"]),
    ], {"stripe_api_read": lambda a: structured({"data": [{"id": "po_1", "amount": 5000}]}), "stripe_api_write": write})


def stripe_bridge(effects, *, observed=None, policy=None):
    cfg = example("stripe.mcp.yaml")
    t = stripe_server(effects)
    native = {"stripe_refund_read_back": lambda lookup, expected: observed if observed is not None else (
        {"amount": effects["refunds"][-1]["amount"], "payment_intent": effects["refunds"][-1]["payment_intent"]} if effects.get("refunds") else None)}
    b = GovernedMcpBridge(cfg, {"stripe": t}, journal=McpJournal.memory(), pins=PinStore(), native_verifiers=native,
                          policy=policy or resolver(registry_for_config(cfg)))
    return b, t


def test_stripe_discovery_offers_only_what_was_declared_and_pinned():
    effects = {}
    b, t = stripe_bridge(effects)
    rep = b.discover()[0]
    assert rep.undeclared == ("send_money", "stripe_api_search")
    assert {k: v[0] for k, v in rep.states.items()} == {"stripe_api_read": "unpinned", "stripe_api_write": "unpinned"}
    gw, _, _ = gateway(b)
    assert gw.capabilities_for(PRINCIPAL) == []                       # nothing is callable before an operator pins
    b.pin_declared("stripe", by="ops@example")
    names = {c["name"]: c for c in gw.capabilities_for(PRINCIPAL)}
    assert set(names) == {"mcp.stripe.stripe_api_read", "mcp.stripe.stripe_api_write"}
    assert names["mcp.stripe.stripe_api_write"]["approval"] == "mandatory" and names["mcp.stripe.stripe_api_read"]["approval"] == "auto"
    assert call(gw, "mcp.stripe.send_money", {"amount": 1}).status is GatewayStatus.DENIED


def test_stripe_read_is_governed_by_the_provider_policy_in_the_file():
    effects = {}
    b, t = stripe_bridge(effects)
    b.discover()
    b.pin_declared("stripe", by="ops@example")
    # the example permits operational + inference, not disclosure to an external model: returning it through the gateway is refused
    gw, _, _ = gateway(b)
    refused = call(gw, "mcp.stripe.stripe_api_read", {"method": "GET", "path": "/v1/payouts"})
    assert refused.status is GatewayStatus.ERROR and refused.error == "mcp_policy_denied" and t.calls == []
    ok = b.execute("stripe", "stripe_api_read", {"method": "GET", "path": "/v1/payouts"}, CallContext(uses=frozenset({DataUse.OPERATIONAL, DataUse.INFERENCE})))
    assert ok.ok and ok.output["provenance"]["provider"] == "stripe" and ok.output["provenance"]["capability"] == "billing.payout.read"
    assert "model_training" not in ok.output["provenance"]["permitted_uses"]


def test_stripe_write_needs_approval_and_is_verified_by_the_native_read_back():
    effects = {}
    b, t = stripe_bridge(effects)
    b.discover()
    b.pin_declared("stripe", by="ops@example")
    gw, approvals, _ = gateway(b)
    args = {"method": "POST", "path": "/v1/refunds", "params": {"payment_intent": "pi_1", "amount": 500}}
    # the gateway returns data to an agent (disclosure): the example's write policy permits operational use only, so run it as the operator would, in-house
    assert call(gw, "mcp.stripe.stripe_api_write", args, "k1").status is GatewayStatus.PENDING_APPROVAL and not t.calls
    approve_all(approvals)
    res = call(gw, "mcp.stripe.stripe_api_write", args, "k1")
    assert res.error == "mcp_policy_denied" and effects["refunds"] == []                  # fail closed: nothing was sent
    r = b.execute("stripe", "stripe_api_write", args, CallContext(uses=frozenset({DataUse.OPERATIONAL})))
    assert r.ok and r.receipt.verification == "verified" and r.receipt.independence == "native"
    assert effects["refunds"] == [{"payment_intent": "pi_1", "amount": 500}]


def test_stripe_write_whose_native_read_back_disagrees_is_held():
    effects = {}
    b, t = stripe_bridge(effects, observed={"amount": 999, "payment_intent": "pi_1"})
    b.discover()
    b.pin_declared("stripe", by="ops@example")
    args = {"method": "POST", "path": "/v1/refunds", "params": {"payment_intent": "pi_1", "amount": 500}}
    r = b.execute("stripe", "stripe_api_write", args, CallContext(uses=frozenset({DataUse.OPERATIONAL})))
    assert r.status == "held" and r.receipt.verification == "refuted" and b.journal.get(r.call_id).state == J.REFUTED


# ── QuickBooks (fake) ───────────────────────────────────────────────────────────────────
def qb_server(state):
    def create(args):
        state.setdefault("invoices", []).append({"doc_number": args["doc_number"], "total_amt": args["total_amt"], "customer_ref": args["customer_ref"]})
        return structured({"ok": True})

    def search(args):
        return structured({"invoices": [i for i in state.get("invoices", []) if i["doc_number"] == args.get("doc_number")]})
    return ListTransport([
        tool("get_company_info", {}), tool("search_invoices", {"doc_number": {"type": "string"}}), tool("get_invoice", {"id": {"type": "string"}}),
        tool("get_profit_and_loss", {}), tool("get_balance_sheet", {}),
        tool("create_invoice", {"doc_number": {"type": "string"}, "total_amt": {"type": "number"}, "customer_ref": {"type": "string"}},
             ["doc_number", "total_amt", "customer_ref"]),
        tool("delete_invoice", {"id": {"type": "string"}}),                                            # a write the read-only declaration never names
    ], {"search_invoices": search, "create_invoice": create, "get_company_info": lambda a: structured({"name": "Sandbox Co"}),
        "get_invoice": lambda a: structured({}), "get_profit_and_loss": lambda a: structured({}), "get_balance_sheet": lambda a: structured({})})


def test_quickbooks_read_only_declaration_offers_reads_and_nothing_else():
    cfg = example("quickbooks.mcp.yaml")
    b = GovernedMcpBridge(cfg, {"quickbooks": qb_server({})}, journal=McpJournal.memory(), pins=PinStore(), policy=resolver(registry_for_config(cfg)))
    rep = b.discover()[0]
    assert set(rep.undeclared) == {"create_invoice", "delete_invoice"}                  # even if the QUICKBOOKS_DISABLE_* switches were ignored
    b.pin_declared("quickbooks", by="ops@example")
    gw, approvals, _ = gateway(b)
    offered = {c["name"] for c in gw.capabilities_for(PRINCIPAL)}
    assert offered == {f"mcp.quickbooks.{n}" for n in ("get_company_info", "search_invoices", "get_invoice", "get_profit_and_loss", "get_balance_sheet")}
    assert call(gw, "mcp.quickbooks.create_invoice", {"doc_number": "1", "total_amt": 1, "customer_ref": "c"}).status is GatewayStatus.DENIED


def test_quickbooks_write_variant_creates_one_invoice_after_approval_and_reads_it_back():
    state = {}
    qcfg = example("quickbooks.write.mcp.yaml")
    b = GovernedMcpBridge(qcfg, {"quickbooks": qb_server(state)}, journal=McpJournal.memory(), pins=PinStore(), policy=resolver(registry_for_config(qcfg)))
    b.discover()
    b.pin_declared("quickbooks", by="ops@example")
    gw, approvals, _ = gateway(b)
    args = {"doc_number": "INV-7", "total_amt": 120.5, "customer_ref": "cust-1"}
    assert call(gw, "mcp.quickbooks.create_invoice", args, "k1").status is GatewayStatus.PENDING_APPROVAL
    assert state == {}
    r = b.execute("quickbooks", "create_invoice", args, CallContext(uses=frozenset({DataUse.OPERATIONAL})))
    assert r.ok and r.receipt.verification == "verified" and len(state["invoices"]) == 1
    rec = b.journal.get(r.call_id)
    assert rec.state == J.VERIFIED and "invoices[0].total_amt" in rec.plan["expected_h"] and rec.plan["expected"] == {}


# ── the examples against the SHIPPED registry (the default policy of record) ───────────────────────
def test_with_the_shipped_registry_the_example_capabilities_resolve_and_are_still_refused():
    """Fail closed, stated plainly. After the provider-policy registry merged, every capability name the examples use is registered in
    connector_capabilities.yaml (stripe: billing.payout.read, billing.refund.execute; quickbooks: accounting.invoice.read plus the three
    MCP-only AVAILABLE_UNVERIFIED rows), so the registry RESOLVES them (no `policy_unknown`). Resolving is not permitting: on the MCP channel
    the registry does not record agent registration as done (Stripe: required, unregistered; QuickBooks: unknown), so no use is permitted and the call is refused before it reaches the server."""
    import glob
    import yaml
    from agentic_os.governed_mcp import RegistryPolicyResolver
    res = RegistryPolicyResolver(conditions=["customer_authorised_connection", "internal_business_purpose_only", "application_purpose_only"])
    seen = 0
    for path in sorted(glob.glob(os.path.join(EXAMPLES, "*.yaml"))):
        for server in yaml.safe_load(open(path))["servers"].values():
            for tool, spec in server["tools"].items():
                pol = res.resolve(server["provider"], spec["provider_capability"])
                assert pol is not None, f"{os.path.basename(path)}:{tool} names {server['provider']}/{spec['provider_capability']}, which the shared registry does not know"
                assert DataUse.OPERATIONAL not in pol.permitted and DataUse.MODEL_TRAINING not in pol.permitted, (path, tool)
                seen += 1
    assert seen >= 9
    effects = {}
    cfg = example("stripe.mcp.yaml")
    t = stripe_server(effects)
    b = GovernedMcpBridge(cfg, {"stripe": t}, journal=McpJournal.memory(), pins=PinStore(), conditions=["customer_authorised_connection", "internal_business_purpose_only"])
    b.discover()
    b.pin_declared("stripe", by="ops@example")
    r = b.execute("stripe", "stripe_api_read", {"method": "GET", "path": "/v1/payouts"}, CallContext(uses=frozenset({DataUse.OPERATIONAL})))
    assert r.status == "refused" and r.error == "mcp_policy_denied" and r.receipt.policy["reason"] == "use_not_permitted" and t.calls == []


def test_a_capability_the_shipped_registry_does_know_is_still_held_to_its_recorded_terms():
    # stripe/billing.refund.execute is in the shipped registry: operational use is RESTRICTED (conditions), training PROHIBITED,
    # agent registration on the MCP channel is required and recorded as UNREGISTERED. None of that can be argued away from the MCP file.
    from agentic_os.governed_mcp import RegistryPolicyResolver
    res = RegistryPolicyResolver(conditions=["customer_authorised_connection", "internal_business_purpose_only"])
    pol = res.resolve("stripe", "billing.refund.execute")
    assert pol is not None and DataUse.MODEL_TRAINING not in pol.permitted and DataUse.INFERENCE not in pol.permitted
    assert dict(pol.detail)["agent_registration_metered"].startswith("deny:")                 # MCP channel: registration required, not registered
    assert DataUse.OPERATIONAL not in pol.permitted                                            # so a call through MCP is not made
    assert res.resolve("stripe", "billing.not_a_capability") is None and res.resolve("nobody", "x") is None
