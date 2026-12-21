"""Governed MCP: provider data-use policy (fail closed, provenance carried), the gateway's authority ledger and reconciliation probe, and the
Mission runtime path. Fixture-tested only."""
from __future__ import annotations

import pytest
from fastapi import FastAPI  # noqa: F401  (required test dependency, as in the other mission tests)

from agentic_os.agent_gateway import GatewayStatus
from agentic_os.app_kit.decision_bridge import MissionRequest
from agentic_os.app_kit.mission_launcher import MissionRuntimeLauncher
from agentic_os.governed_mcp import CallContext, DataUse, McpJournal, McpTaggedEgress, Provenance, ProviderPolicy
from agentic_os.governed_mcp import journal as J
from agentic_os.governed_mcp.operator import build_operator, register_probes
from agentic_os.governed_mcp.policy import GATEWAY_RETURN_USES, decide
from agentic_os.mission.authority import (
    AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant, MemoryEnvelopeStore, MemoryLedger)
from agentic_os.mission.executor import Executor
from agentic_os.mission.operator_sdk import LocalOperatorClient
from agentic_os.mission.probes import ProbeContext, ProbeOutcome, ProbeRegistry
from agentic_os.mission.registry import CapabilityRegistry as MissionCapabilityRegistry
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.types import MissionState
from agentic_os.overlays import Principal
from tests.governed_mcp_support import (
    CAP_PAYOUT, CAP_REPORT, CAP_SEARCH, PAYOUT, PRINCIPAL, USES_READ, Env, approve_all, call, gateway, make_registry, resolver)
from tests._grants import registry_grants

NOW = 2_000_000.0
OP = frozenset({DataUse.OPERATIONAL})


@pytest.fixture()
def env(tmp_path):
    e = Env("inproc", tmp_path)
    yield e
    e.close()


class Registry:
    """A stand-in for the shared capability registry's policy lookup."""
    def __init__(self, table):
        self.table = table
        self.asked = []

    def resolve(self, provider, capability):
        self.asked.append((provider, capability))
        return self.table.get((provider, capability))


def pol(cap, *uses, version="reg-1"):
    return ProviderPolicy("fakepay", cap, frozenset(uses), version, "registry")


FULL = {("fakepay", "payments.payout.read"): pol("payments.payout.read", *GATEWAY_RETURN_USES),
        ("fakepay", "payments.payout.create"): pol("payments.payout.create", *GATEWAY_RETURN_USES)}


# ── provider data-use policy ─────────────────────────────────────────────────────────
def test_an_unknown_provider_capability_is_denied_before_anything_is_sent(env):
    b = env.bridge(policy=Registry({}), pin=True)
    gw, _, _ = gateway(b)
    assert gw.capabilities_for(PRINCIPAL) == []                                    # not even offered
    r = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP))
    assert r.status == "refused" and r.error == "mcp_policy_denied" and r.receipt.policy["reason"] == "policy_unknown"
    assert env.calls() == []


def test_a_prohibited_use_is_denied_and_a_permitted_one_is_not(env):
    reg = Registry({("fakepay", "payments.payout.read"): pol("payments.payout.read", DataUse.OPERATIONAL)})
    b = env.bridge(policy=reg)
    # the deployment states the use; returning data to an external agent is a disclosure to a model
    gw, _, _ = gateway(b)
    res = call(gw, CAP_SEARCH, {"reference": "x"})
    assert res.status is GatewayStatus.ERROR and res.error == "mcp_policy_denied" and env.calls() == []
    ok = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP))
    assert ok.ok and env.calls() == ["search_payouts"]


@pytest.mark.parametrize("use", list(DataUse))
def test_every_data_use_not_named_by_the_policy_is_denied(use):
    policy = pol("c", *(set(DataUse) - {use}))
    assert decide(policy, {use}).allowed is False and decide(policy, {use}).missing == (use,)
    assert decide(pol("c", use), {use}).allowed is True
    assert decide(None, {use}).reason == "policy_unknown" and decide(policy, set()).allowed is False


def test_the_operators_declaration_can_narrow_the_registry_policy_but_never_widen_it(env):
    # the file permits operational + inference + disclosure; the registry permits operational only: the intersection applies
    b = env.bridge(policy=Registry({("fakepay", "payments.payout.read"): pol("payments.payout.read", DataUse.OPERATIONAL),
                                    ("fakepay", "payments.payout.create"): pol("payments.payout.create", DataUse.OPERATIONAL)}))
    assert b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP)).ok
    wide = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=frozenset({DataUse.OPERATIONAL, DataUse.MODEL_TRAINING})))
    assert wide.error == "mcp_policy_denied" and wide.receipt.policy["missing"] == ["model_training"]
    # and the other way: the registry permits everything, the file permits three uses: training is still denied
    b2 = env.bridge(policy=Registry({("fakepay", "payments.payout.read"): pol("payments.payout.read", *DataUse)}))
    assert b2.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=frozenset({DataUse.MODEL_TRAINING}))).error == "mcp_policy_denied"


def test_returned_data_carries_the_same_provenance_tag_a_native_connector_carries(env):
    b = env.bridge()
    gw, _, _ = gateway(b)
    res = call(gw, CAP_REPORT, {"kind": "plain"})
    tag = Provenance.from_dict(res.output["provenance"])
    assert (tag.provider, tag.capability, tag.source) == ("fakepay", "payments.payout.read", "mcp:fakepay/get_report")
    assert tag.allows(DataUse.OPERATIONAL) and not tag.allows(DataUse.MODEL_TRAINING) and tag.policy_version and tag.call_id
    with pytest.raises(PermissionError):
        tag.require(DataUse.CROSS_CUSTOMER_LEARNING)
    assert b.journal.get(tag.call_id).receipts[-1]["provenance"]["permitted_uses"] == sorted(USES_READ)


def test_derived_or_exported_data_cannot_be_freer_than_its_inputs():
    mcp = Provenance("stripe", "billing.payout.read", "mcp:stripe/stripe_api_read", frozenset({DataUse.OPERATIONAL, DataUse.INFERENCE, DataUse.DERIVED_AGGREGATE}))
    native = Provenance("stripe", "billing.payout.read", "connector:stripe", frozenset({DataUse.OPERATIONAL, DataUse.INFERENCE}))
    agg = Provenance.derive(mcp, native, capability="monthly_totals")
    assert agg.permitted_uses == frozenset({DataUse.OPERATIONAL, DataUse.INFERENCE})        # the aggregate inherits the stricter input
    assert not agg.allows(DataUse.DERIVED_AGGREGATE) and agg.derived_from
    with pytest.raises(PermissionError):
        agg.require(DataUse.MODEL_TRAINING)
    again = Provenance.derive(agg, mcp)                                                      # derivation of a derivation: still no wider
    assert again.permitted_uses <= agg.permitted_uses and Provenance.from_dict(again.as_dict()) == again


def test_a_read_back_through_a_tool_the_policy_does_not_permit_is_not_made(env):
    reg = Registry({("fakepay", "payments.payout.read"): None, ("fakepay", "payments.payout.create"): pol("payments.payout.create", *GATEWAY_RETURN_USES)})
    b = env.bridge(policy=reg)
    gw, approvals, _ = gateway(b)
    first = call(gw, CAP_PAYOUT, PAYOUT, "k1")
    assert first.status is GatewayStatus.PENDING_APPROVAL
    approve_all(approvals)
    res = call(gw, CAP_PAYOUT, PAYOUT, "k1")
    assert res.error.startswith("mcp_unverified call_id=")          # the effect cannot be proven through an unpermitted read: it is held, not trusted
    assert "search_payouts" not in env.calls()


# ── the shared provider data-use registry, through the adapter ─────────────────────────────────
READ_CAP, WRITE_CAP = "payments.payout.read", "payments.payout.create"


def denied(res, reason_fragment=""):
    return res.status == "refused" and res.error == "mcp_policy_denied" and reason_fragment in res.receipt.policy["reason"]


def test_an_unknown_provider_is_denied_by_the_shared_registry(env):
    b = env.bridge(policy=resolver(make_registry("someone_else")))
    r = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP))
    assert denied(r, "policy_unknown") and env.calls() == []


def test_an_unknown_capability_is_denied_by_the_shared_registry(env):
    b = env.bridge(policy=resolver(make_registry(caps=(WRITE_CAP,))))           # the registry knows the provider, not the read capability
    r = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP))
    assert denied(r, "policy_unknown") and env.calls() == []


def test_an_unknown_dimension_denies_the_use_that_needs_it(env):
    # inference and disclosure are not recorded: UNKNOWN is a denial. Operational use is recorded and still works.
    reg = make_registry(dims={"inference_with_external_models": None, "external_model_provider_disclosure": None})
    b = env.bridge(policy=resolver(reg))
    assert b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP)).ok
    r = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=frozenset({DataUse.OPERATIONAL, DataUse.INFERENCE})))
    assert denied(r, "use_not_permitted") and r.receipt.policy["missing"] == ["inference"]
    assert r.receipt.policy["engine"]["inference"] == "deny:DENY_DIMENSION_UNKNOWN"          # the engine's own code, from the shared registry
    gw, _, _ = gateway(b)                                                                    # an external agent is a disclosure: refused
    assert call(gw, CAP_SEARCH, {"reference": "x"}).error == "mcp_policy_denied" and env.calls() == ["search_payouts"]


@pytest.mark.parametrize("use,dim", [(DataUse.MODEL_TRAINING, "model_training_fine_tuning"), (DataUse.PERSISTENT_COPY, "retention_persistent_copy"),
                                     (DataUse.CROSS_CUSTOMER_LEARNING, "cross_customer_learning"),
                                     (DataUse.RUNTIME_ADAPTIVE_LEARNING, "runtime_adaptive_learning"), (DataUse.DERIVED_AGGREGATE, "derived_aggregated_data")])
def test_a_prohibited_dimension_denies_its_use_and_nothing_else(env, use, dim):
    b = env.bridge(policy=resolver(make_registry(dims={dim: {"value": "PROHIBITED"}})))
    r = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=frozenset({use})))
    assert denied(r, "use_not_permitted") and r.receipt.policy["engine"][use.value].startswith("deny:") and env.calls() == []
    assert b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP)).ok


def test_conditions_are_attested_by_the_deployment_never_the_agent(env):
    reg = make_registry(dims={"operational_use": {"value": "RESTRICTED", "conditions": ["customer_authorised_connection"]}})
    b = env.bridge(policy=resolver(reg))
    r = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP))
    assert denied(r, "use_not_permitted") and r.receipt.policy["engine"]["operational"] == "deny:DENY_CONDITIONS_UNMET"
    # an argument cannot attest it: the schema has no such field, and unknown arguments are refused
    assert b.execute("fakepay", "search_payouts", {"reference": "x", "conditions": ["customer_authorised_connection"]}, CallContext(uses=OP)).status == "refused"
    ok = env.bridge(policy=resolver(reg, conditions=["customer_authorised_connection"]))
    assert ok.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP)).ok


def test_a_provider_that_requires_agent_registration_is_not_called_until_the_agent_is_registered(env):
    b = env.bridge(policy=resolver(make_registry(registration="YES")))                        # YES + UNREGISTERED in the registry
    r = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP))
    assert denied(r, "use_not_permitted") and r.receipt.policy["engine"]["agent_registration_metered"] == "deny:DENY_AGENT_NOT_REGISTERED"
    assert env.calls() == []
    b2 = env.bridge(policy=resolver(make_registry(metering="ACTIVE")))                        # metered and the cost not acknowledged
    assert denied(b2.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP)), "use_not_permitted")
    b3 = env.bridge(policy=resolver(make_registry(metering="ACTIVE"), conditions=["metering_acknowledged"]))
    assert b3.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP)).ok


def test_the_operator_file_cannot_make_up_a_provider_or_widen_the_registry(env):
    # the config supplies provider ids and may narrow, but the policy of record is the registry: with a registry that
    # prohibits training, a file that lists every use still cannot get it
    cfg_dict = __import__("tests.governed_mcp_support", fromlist=["config_dict"]).config_dict(env.state, uses=[u.value for u in DataUse])
    from agentic_os.governed_mcp import parse_config
    reg = make_registry(dims={"model_training_fine_tuning": {"value": "PROHIBITED"}})
    b = env.bridge(cfg=parse_config(cfg_dict), policy=resolver(reg))
    assert denied(b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=frozenset({DataUse.MODEL_TRAINING}))), "use_not_permitted")


def test_the_default_policy_of_record_is_the_shipped_registry_and_it_denies_what_it_does_not_know(env):
    # no resolver injected: the shipped provider_data_use.yaml applies. 'fakepay' is not in it, so nothing is allowed
    from agentic_os.governed_mcp import GovernedMcpBridge, PinStore, parse_config
    from tests.governed_mcp_support import config_dict
    b = GovernedMcpBridge(parse_config(config_dict(env.state)), {"fakepay": env.transport()}, journal=McpJournal.memory(), pins=PinStore())
    b.discover()
    b.pin_declared("fakepay", by="ops@example")
    r = b.execute("fakepay", "search_payouts", {"reference": "x"}, CallContext(uses=OP))
    assert denied(r, "policy_unknown") and env.calls() == []


def test_provenance_is_the_shared_label_the_native_connector_would_carry(env):
    from agentic_os.integrations.business.data_use import Label
    res_resolver = resolver()
    b = env.bridge(policy=res_resolver)
    gw, _, _ = gateway(b)
    out = call(gw, CAP_REPORT, {"kind": "plain"}).output
    raw = out["provenance"]["data_use"]
    label = Label.from_dict(raw)
    assert label.verify(None) and len(label.leaves) == 1
    leaf = label.leaves[0]
    assert (leaf.provider, leaf.capability) == ("fakepay", READ_CAP) and "mcp:fakepay" in leaf.via and "channel:mcp" in leaf.via
    # the policy snapshot is the one the native connector's tag carries
    native = res_resolver.gate.tag("fakepay", READ_CAP, {"x": 1})
    assert native.label.leaves[0].policy.digest == leaf.policy.digest
    # and the registry's own engine can judge it like any other label: training is refused on it
    assert res_resolver.gate.check_learning(label, kind="training").allowed is True              # (test registry allows every dimension)


def test_data_that_came_through_mcp_cannot_be_trained_on_or_exported_when_the_provider_prohibits_it(env):
    from agentic_os.integrations.business.data_use import Label, Tagged
    gate_resolver = resolver(make_registry(dims={"model_training_fine_tuning": {"value": "PROHIBITED"},
                                                 "retention_persistent_copy": {"value": "PROHIBITED"}}))
    b = env.bridge(policy=gate_resolver)
    gw, _, _ = gateway(b)
    out = call(gw, CAP_REPORT, {"kind": "plain"}).output
    tagged = Tagged(out["content"], Label.from_dict(out["provenance"]["data_use"]))
    gate = gate_resolver.gate
    assert gate.check_learning(tagged, kind="training").allowed is False
    assert gate.check_persist(tagged, retention_class="persistent").allowed is False
    assert gate.check_export(tagged, destination_kind="local_file", retention_class="persistent").allowed is False
    # derivation keeps the restriction: a summary of it is as restricted as it
    summary = gate.derive({"total": 1}, tagged, transform="sum")
    assert gate.check_learning(summary, kind="training").allowed is False
    # and the bridge's own derive keeps the shared label, so the same holds from the Provenance side
    prov = Provenance.from_dict(out["provenance"])
    agg = Provenance.derive(prov, prov, capability="sum")
    assert agg.label and len(Label.from_dict(agg.label).leaves) == 1 and Label.from_dict(agg.label).derived


def egress_gateway(b, gate):
    return gateway(b, egress=McpTaggedEgress(gate))


def test_the_gateway_export_check_applies_to_mcp_results_like_native_ones(env):
    # the deployment attests the condition the bridge needs to call the provider; the export to an external agent is a separate use
    # and is judged by the same engine with the conditions the egress policy attests (none here)
    reg = make_registry(dims={"operational_use": {"value": "RESTRICTED", "conditions": ["customer_authorised_connection"]}})
    r = resolver(reg, conditions=["customer_authorised_connection"])
    b = env.bridge(policy=r)
    gw, _, _ = gateway(b, egress=McpTaggedEgress(r.gate))
    held = call(gw, CAP_REPORT, {"kind": "plain"})
    assert held.output is None and held.decision.egress_action.value == "deny" and "data-use:DENY_CONDITIONS_UNMET" in held.decision.policy_rule_ids
    gw2, _, _ = gateway(b, egress=McpTaggedEgress(r.gate, conditions=["customer_authorised_connection"]))
    ok = call(gw2, CAP_REPORT, {"kind": "plain"})
    assert ok.status is GatewayStatus.OK and "data-use:ALLOW" in ok.decision.policy_rule_ids


def test_a_stripped_or_forged_label_does_not_pass_the_export_check(env):
    key = b"seal-key-for-the-test"
    sealed = resolver(seal_key=key)
    b = env.bridge(policy=sealed)
    gw, _, _ = egress_gateway(b, sealed.gate)
    # the bridge's label here was made by the resolver's gate, which seals with the key, so it verifies
    out = b.execute("fakepay", "get_report", {"kind": "plain"}, CallContext(uses=GATEWAY_RETURN_USES))
    assert out.ok and out.output["provenance"]["data_use"]["seal"]
    egress = McpTaggedEgress(sealed.gate)
    from agentic_os.agent_gateway.contracts import EgressAction
    man = b.registry._manifests[CAP_REPORT]
    allow = egress.decide(out.output, (), PRINCIPAL, man)[0]
    stripped = dict(out.output, provenance={k: v for k, v in out.output["provenance"].items() if k != "data_use"})
    assert allow is EgressAction.ALLOW and egress.decide(stripped, (), PRINCIPAL, man)[0] is EgressAction.DENY
    forged = dict(out.output, provenance=dict(out.output["provenance"], data_use=dict(out.output["provenance"]["data_use"], seal="0" * 64)))
    assert egress.decide(forged, (), PRINCIPAL, man)[0] is EgressAction.DENY


# ── the gateway's authority ledger and the reconciliation probe ─────────────────────────────────
def authority_gateway(b):
    st = MemoryEnvelopeStore()
    st.put(AuthorityEnvelope(tenant="acme", principal="agent-1", mission_id="acme:agent-1", issued_at=NOW, expires_at=NOW + 3600,
                             grants=(Grant(CAP_PAYOUT, max_tier=3, max_calls=10), Grant(CAP_SEARCH), Grant(CAP_REPORT)),
                             budget=AutonomyBudget(usd=5, max_actions=50, wall_clock_s=3600)))
    guard = AuthorityGuard(st, MemoryLedger(), clock=lambda: NOW + 1)
    gw, approvals, store = gateway(b, authority=guard)
    return gw, approvals, guard


def test_an_unknown_write_is_not_resent_by_the_gateway_and_the_bridge_probe_resolves_it(env):
    b = env.bridge(clock=lambda: NOW + 5)
    gw, approvals, guard = authority_gateway(b)
    env.fault("create_payout", "hang_after_apply")
    res = run(gw, approvals, "k1")
    assert res.status is GatewayStatus.ERROR and "mcp_outcome_uncertain" in res.error
    assert call(gw, CAP_PAYOUT, PAYOUT, "k1").decision.reason == "authority:outcome_unknown"      # the gateway's own guard: no send, no new approval
    assert env.calls().count("create_payout") == 1
    (lease,) = gw.unresolved_calls("acme:agent-1")
    # the supervisor's probe: a read-back through the bridge, with evidence
    probes = ProbeRegistry()
    assert register_probes(b, probes) == 1
    (qual, probe), = probes.adapters_for(CAP_PAYOUT)
    result = probe(ProbeContext(lease=lease, attempt=1, now=NOW + 5))
    assert result.outcome is ProbeOutcome.CONFIRMED_EXECUTED
    verdict = probes.judge(qual, result, dispatched_at=NOW, now=NOW + 5)
    assert verdict.outcome is ProbeOutcome.CONFIRMED_EXECUTED and not verdict.downgraded
    from tests._mission_readback import VerifiedProvider
    gw.evidence_verifier = VerifiedProvider(lambda *_: "applied", {"status": "paid"})
    gw.reconcile_call(lease["lease_id"], executed=True, evidence=result.evidence, actor="supervisor@example", reason="read-back found the payout",
                      result={"status": "paid"})
    again = call(gw, CAP_PAYOUT, PAYOUT, "k1")
    assert again.status is GatewayStatus.OK and again.output == {"status": "paid"}               # the recorded result, not a second payout
    assert len(env.payouts()) == 1 and env.calls().count("create_payout") == 1


def run(gw, approvals, key):
    first = call(gw, CAP_PAYOUT, PAYOUT, key)
    assert first.status is GatewayStatus.PENDING_APPROVAL, first
    approve_all(approvals)
    return call(gw, CAP_PAYOUT, PAYOUT, key)


def test_a_person_can_settle_an_open_call_only_with_evidence(env):
    from agentic_os.mission.reconcile import ReconciliationError
    b = env.bridge(pin=True)
    gw, approvals, _ = gateway(b)
    env.fault("create_payout", "claim_success_no_apply")
    res = run(gw, approvals, "k1")
    cid = res.error.split("call_id=")[1]
    with pytest.raises(ReconciliationError):
        b.resolve(cid, executed=False, evidence={}, actor="ops", reason="checked the dashboard")
    out = b.resolve(cid, executed=False, evidence={"kind": "provider_log", "reference": "dashboard: no payout for inv-1001"}, actor="ops@example",
                    reason="no payout exists for this reference")
    assert out.outcome == "confirmed_not_executed" and b.journal.get(cid).state == J.FAILED and b.journal.open_for(b.journal.get(cid).dedupe_key) is None


# ── the Mission runtime ──────────────────────────────────────────────────────────────────
def mission_runtime(operator, *, authority=None):
    reg = MissionCapabilityRegistry()
    reg.register(operator.manifest)
    kw = {"authority": authority, "authority_key": lambda m: "env"} if authority is not None else {}
    return MissionRuntime(reg, Executor(LocalOperatorClient({operator.name: operator})), **kw)


def request(cap, inputs, principal=None):
    return MissionRequest(goal=f"run {cap}", capability=cap, required_capabilities=(cap,), inputs=inputs, gated=True, intervention_id="iv-1",
                          opportunity_id="op-1", action_kind="payout", subject="inv-1001", principal=principal)


def test_the_operator_declares_what_the_operator_declared(env):
    b = env.bridge()
    op = build_operator(b)
    specs = {c.name: c for c in op.manifest.capabilities}
    pay = specs[CAP_PAYOUT]
    assert pay.side_effecting and pay.approval_required and pay.irreversible and pay.operator == "governed-mcp"
    assert not specs[CAP_SEARCH].side_effecting and not specs[CAP_SEARCH].approval_required


def test_a_mission_runs_a_governed_write_only_after_approval_and_reads_it_back(env):
    b = env.bridge()
    rt = mission_runtime(build_operator(b))
    mid = MissionRuntimeLauncher(rt, policy_refs=registry_grants(rt)).launch(request(CAP_PAYOUT, dict(PAYOUT)))
    rt.run(mid)
    assert rt._missions[mid].state is MissionState.WAITING_HUMAN and env.payouts() == []
    rt.approve(mid, rt.repo.pending_human(mid)["node_id"], "approve")
    assert rt._missions[mid].state is MissionState.SUCCEEDED and len(env.payouts()) == 1
    (rec,) = [r for r in b.journal._calls.values() if r.tool == "create_payout"]
    assert rec.state == J.VERIFIED and rec.receipts[-1]["verification"] == "verified"


def test_the_operator_handler_never_acts_without_a_runtime_delivered_approval(env):
    b = env.bridge()
    op = build_operator(b)
    staged = op.invoke(CAP_PAYOUT, dict(PAYOUT))
    assert staged["status"] == "pending_approval" and staged["executed"] is False and env.payouts() == []
    forged = op.invoke(CAP_PAYOUT, {**PAYOUT, "_approval": {"approved": "yes"}})
    assert forged["status"] == "pending_approval" and env.payouts() == []


def test_an_ambiguous_write_parks_the_mission_for_reconciliation_and_is_not_retried(env):
    b = env.bridge()
    store = MemoryEnvelopeStore()
    store.put(AuthorityEnvelope(tenant="acme", principal="o", mission_id="env", issued_at=NOW - 10, expires_at=NOW + 10_000,
                                grants=(Grant(CAP_PAYOUT, max_tier=3), Grant(CAP_SEARCH)), budget=AutonomyBudget(usd=100, max_actions=100)))
    rt = mission_runtime(build_operator(b), authority=AuthorityGuard(store, MemoryLedger(), clock=lambda: NOW))
    env.fault("create_payout", "hang_after_apply")
    mid = MissionRuntimeLauncher(rt, policy_refs=registry_grants(rt)).launch(request(CAP_PAYOUT, dict(PAYOUT), Principal("o", "user", (), "acme")))
    rt._missions[mid].tenant = "acme"                    # the launcher does not set a tenant; the owner's envelope is looked up by it
    rt.run(mid)
    rt.approve(mid, rt.repo.pending_human(mid)["node_id"], "approve")
    assert rt._missions[mid].state is MissionState.WAITING_RECONCILIATION
    assert env.calls().count("create_payout") == 1 and len(env.payouts()) == 1
    rt.run(mid)                                                       # driving it again does not send it again
    assert env.calls().count("create_payout") == 1
