"""Bypass detection (owner requirement 1): a send or a provider write cannot run except through the guard.

FIXTURE-TESTED (simulators). Three layers: (A) behaviour: every registered outbound capability, under every condition that must stop it, leaves the
provider untouched; (B) structure: nothing outside the boundary can make an adapter act, and no outbox is built without a guard; (C) classification:
every side-effecting gateway capability in the product is accounted for, so a new one cannot be added without a decision.
"""
from __future__ import annotations

import ast
import pathlib

import pytest

from agentic_os.agent_gateway import outbound_capabilities
from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.integration.adapters import HttpAdapter, SimAdapter
from agentic_os.integration.outbound import DispatchTicket, OutboundBoundary, TicketMint, UngovernedDispatch
from agentic_os.integration.outbox import Effect, EffectOutbox, GuardRequired
from tests.outbound_world import T, Clock, World, crm_grant

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "agentic_os"


@pytest.fixture
def w(tmp_path):
    return World(tmp_path / "w")


def _effect(w, key="k-direct-1"):
    return Effect(tenant=T, binding_id="b-mail", provider="gmail", operation="email.message.send", idempotency_key=key, payload={"text": "hi"},
                  subject="lead1@example.invalid", channel="email", purpose="service")


# ═══ A. behaviour ════════════════════════════════════════════════════════════════════════════════════
def _args_for(w, cap, key):
    if cap == "comms.send":
        return w.args(key)
    if cap == "crm.person.upsert":
        return dict(binding_id="b-crm", email=f"{key}@example.invalid", first="A", last="B", idempotency_key=key)
    if cap == "crm.opportunity.create":
        return dict(binding_id="b-crm", person_ref="per_x", name="Enquiry", idempotency_key=key)
    return dict(binding_id="b-crm", opportunity_ref="opp_x", stage="WON", idempotency_key=key)


def test_the_registry_has_exactly_the_declared_outbound_capabilities_and_each_handler_belongs_to_this_boundary(w):
    outbound = [m for m in w.registry.all() if m.side_effecting]
    assert sorted(m.name for m in outbound) == sorted(outbound_capabilities.OUTBOUND_CAPABILITIES)
    for m in outbound:
        h = w.registry.handler(m.name)
        assert getattr(h, "__governed_boundary__", None) == id(w.boundary), f"{m.name} is registered with a handler that is not the boundary's"
        assert m.provider == outbound_capabilities.PROVIDER_MARKER and m.approval_policy.value == "required" and m.idempotent


@pytest.mark.parametrize("cap", outbound_capabilities.OUTBOUND_CAPABILITIES)
def test_no_registered_outbound_capability_reaches_the_provider_without_an_authority(w, cap):
    """No approval, no grant: the gateway parks it and the provider sees nothing; calling the handler directly (as a bypass would) is refused by the guard."""
    a = _args_for(w, cap, "k-noauth")
    r = w.call(cap, a)
    assert r.status is GatewayStatus.PENDING_APPROVAL
    assert w.backend.attempts() == []
    # straight to the handler, skipping the gateway pipeline: the boundary still refuses (a missing approval is a guard refusal at execution)
    out = w.registry.handler(cap)(w.request(cap, a, protocol="direct-handler"), None)
    assert out.output["state"] in ("refused", "failed") and out.output["executed"] is False and out.output["code"] == "approval_required"
    assert w.backend.attempts() == []


STOPPERS = ["halted", "binding_gone", "wrong_provider", "unconsented", "suppressed", "grant_revoked", "credential_revoked_at_provider"]


@pytest.mark.parametrize("stopper", STOPPERS)
def test_every_condition_that_must_stop_a_send_stops_it_even_with_an_approval_and_a_grant(w, stopper):
    a = w.args("k-stop")
    w.standing_policy("p1")
    if stopper in ("grant_revoked",):
        a = dict(a, grant_id="p1")
        w.standing.revoke(T, "p1", actor="owner", reason="test")
    else:
        w.send(a)                                              # parks the proposal
        w.approve(a)
    if stopper == "halted":
        w.boundary.kill(T, actor="owner", reason="test")
    elif stopper == "binding_gone":
        a = dict(a, binding_id="b-nowhere")
    elif stopper == "wrong_provider":
        a = dict(a, provider="stripe")
    elif stopper == "unconsented":
        w.consent.revoke(T, a["subject"], "email", "service", source="inbound_stop", evidence_ref="reply-1")
    elif stopper == "suppressed":
        w.consent.suppress(T, a["subject"], "email", reason="complaint", source="provider_complaint", evidence_ref="c-1")
    elif stopper == "credential_revoked_at_provider":
        w.backend.revoke_credential("sim-key-mail")
    r = w.send(a)
    assert w.backend.messages() == [], stopper
    if stopper == "credential_revoked_at_provider":
        assert r.output["state"] == "failed" and r.output["code"] == "rejected"
    else:
        assert r.status in (GatewayStatus.OK, GatewayStatus.PENDING_APPROVAL, GatewayStatus.ERROR, GatewayStatus.DENIED)
        if r.status is GatewayStatus.OK:
            assert r.output["executed"] is False and r.output["state"] in ("refused", "failed")


def test_the_provider_quota_is_enforced_before_the_provider_is_called(w):
    # gmail: 60 sends a minute per credential; the 61st is refused by the guard, never sent
    w.standing_policy("p1", max_calls=100)
    for i in range(60):
        r = w.send(dict(w.args(f"k-q{i}"), grant_id="p1"))
        assert r.output["state"] == "sent"
    r = w.send(dict(w.args("k-q60"), grant_id="p1"))
    assert r.output["state"] == "refused" and r.output["code"].startswith("quota_exceeded")
    assert len(w.backend.messages()) == 60


# ═══ B. structure ═══════════════════════════════════════════════════════════════════════════════════
def test_an_adapter_called_directly_sends_nothing(w):
    e = _effect(w)
    ad = w.adapters["gmail"](w.bindings.get(T, "b-mail"), "sim-key-mail")
    for ticket in (None, "ticket", DispatchTicket(e.effect_id, 1, "n", "00" * 32), TicketMint().issue(e.effect_id, 1), w.mint.issue("another-effect", 1)):
        with pytest.raises(UngovernedDispatch):
            ad.deliver(e, ticket, "tok")
    assert w.backend.attempts() == []
    ok = ad.deliver(e, w.mint.issue(e.effect_id, 1), "tok")                 # only a ticket the boundary's own mint issued for THIS effect works
    assert ok.kind == "sent"


def test_the_http_adapter_is_governed_the_same_way(w):
    import httpx
    hits = []
    ad = HttpAdapter(w.mint, provider="gmail", base_url="http://sim.invalid", credential="x", transport=httpx.MockTransport(lambda r: hits.append(r) or httpx.Response(200, json={"id": "m"})))
    with pytest.raises(UngovernedDispatch):
        ad.deliver(_effect(w), None, "tok")
    assert hits == []


def test_an_outbox_that_may_run_without_a_guard_cannot_back_a_boundary(w, tmp_path):
    open_outbox = EffectOutbox(str(tmp_path / "open.db"))
    with pytest.raises(ValueError):
        OutboundBoundary(guard=w.guard, outbox=open_outbox, approvals=w.approvals, mint=w.mint, adapters=w.adapters, secrets=w.secrets)
    e = _effect(w)
    eid = w.outbox.enqueue(e)
    with pytest.raises(GuardRequired):
        w.outbox.execute(eid, lambda eff, tok: None)                     # no guard: refused before the row is even claimed
    with pytest.raises(GuardRequired):
        w.outbox.run_pending({"gmail": lambda eff, tok: None})
    assert w.outbox.get(eid)["state"] == "pending" and w.backend.attempts() == []


def test_the_guard_and_the_boundary_must_share_one_approvals_store(w, tmp_path):
    from agentic_os.integration.outbound import OutboundApprovals
    with pytest.raises(ValueError):
        OutboundBoundary(guard=w.guard, outbox=w.outbox, approvals=OutboundApprovals(str(tmp_path / "other.db")), mint=w.mint, adapters=w.adapters, secrets=w.secrets)


_ALLOWED_ADAPTER_CALLERS = {"integration/outbound.py", "integration/adapters.py"}


def _py(root: pathlib.Path):
    return [p for p in root.rglob("*.py") if "__pycache__" not in p.parts]


def test_nothing_in_the_product_calls_an_adapter_or_runs_an_outbox_except_the_boundary():
    """AST scan of every module of the package: ``.deliver(`` / ``._deliver(`` (the only calls that make a provider adapter act) and ``.execute(`` /
    ``.run_pending(`` on an effect outbox appear only in the boundary and the adapters; every ``EffectOutbox(`` built outside tests passes ``require_guard``."""
    offenders = []
    for p in _py(PKG):
        rel = p.relative_to(PKG).as_posix()
        tree = ast.parse(p.read_text())
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                attr = n.func.attr
                if attr in ("deliver", "_deliver") and rel not in _ALLOWED_ADAPTER_CALLERS:
                    offenders.append(f"{rel}:{n.lineno} .{attr}(")
                if attr in ("run_pending",) and rel not in ("integration/outbox.py", "integration/outbound.py"):
                    offenders.append(f"{rel}:{n.lineno} .{attr}(")
                if attr == "execute" and isinstance(n.func.value, ast.Attribute) and n.func.value.attr == "outbox" and rel not in ("integration/outbound.py",):
                    offenders.append(f"{rel}:{n.lineno} outbox.execute(")
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == "EffectOutbox" and rel != "integration/outbox.py":
                kws = {k.arg for k in n.keywords}
                if "require_guard" not in kws:
                    offenders.append(f"{rel}:{n.lineno} EffectOutbox( without require_guard")
    assert not offenders, "\n".join(offenders)


def test_adapter_subclasses_exist_only_where_they_are_ticketed():
    """Every ``GovernedAdapter`` subclass is defined in adapters.py (or a test); a provider client that is not one would be the bypass."""
    where = []
    for p in _py(PKG):
        for n in ast.walk(ast.parse(p.read_text())):
            if isinstance(n, ast.ClassDef) and any(getattr(b, "id", getattr(b, "attr", "")) == "GovernedAdapter" for b in n.bases):
                where.append(p.relative_to(PKG).as_posix())
    assert sorted(where) == ["integration/adapters.py", "integration/adapters.py"]


def test_the_only_registered_senders_are_the_boundarys_handlers(w):
    from agentic_os.agent_gateway.protocols.mcp import McpGatewayBridge   # noqa: F401  (the MCP bridge enumerates the same registry)
    names = {m.name for m in w.registry.all()}
    assert names == set(outbound_capabilities.OUTBOUND_CAPABILITIES)
    for n in names:
        assert w.registry.handler(n).__outbound_capability__ == n


# ═══ C. classification of every side-effecting gateway capability ══════════════════════════════════════
#: files of the gateway that declare a side-effecting capability, and what each is. A NEW file (or an unlisted one) fails the test below: whoever adds one decides.
CLASSIFIED = {
    "outbound_capabilities.py": "GUARDED: behind the outbound boundary (this module)",
    "capabilities.py": "LOCAL: missions.delegate_goal / pause / resume control the Mission Runtime; any provider effect is a mission step, gated by the runtime's own approval and authority, not by this guard",
    "sandbox.py": "LOCAL: a contained local execution (MANDATORY approval); no provider is reached",
    "write_capabilities.py": "LEGACY: crm.request_outreach_send over an integrator's port; not mounted by the product gateway; the production profile refuses a port that is not behind the boundary (tested below)",
    "app_record_capabilities.py": "LEGACY: propose-only; the write is performed by GovernedWrites after a person approves, under the Mission Runtime gate and the agent's authority. It writes notes, comments, drafts and add-if-absent records (never a message to a customer); NOT behind OutboundGuard (gap, W2/W3)",
    "media_capabilities.py": "LEGACY: propose-only through GovernedWrites (media generation, a Postiz draft); NOT behind OutboundGuard (gap, W3)",
    "market_capabilities.py": "LEGACY: propose-only through GovernedWrites (watching a public page); no message or record in a customer provider",
    "economics_capabilities.py": "LEGACY: propose-only through GovernedWrites (payment-correction proposals); never executes; NOT behind OutboundGuard",
    "app_definition_capabilities.py": "LOCAL: application definitions in the local app store; no external provider",
    "product_capabilities.py": "LOCAL: staging and test runs of the integrated products on this host",
}


def test_every_gateway_file_that_declares_a_side_effecting_capability_is_classified():
    found = set()
    for p in sorted((PKG / "agent_gateway").glob("*.py")):
        src = p.read_text()
        if p.name in ("contracts.py", "gateway.py", "registry.py") or "side_effecting" not in src:
            continue
        found.add(p.name)
    assert found == set(CLASSIFIED), f"unclassified: {sorted(found - set(CLASSIFIED))}; stale: {sorted(set(CLASSIFIED) - found)}"
    for name, why in CLASSIFIED.items():
        assert why.split(":")[0] in ("GUARDED", "LOCAL", "LEGACY")


def test_the_legacy_send_seam_is_refused_in_the_production_profile_unless_its_port_is_governed(monkeypatch):
    from agentic_os.agent_gateway.write_capabilities import build_write_registry
    from agentic_os.mission.profile import ProfileError

    class Port:
        def prepare_outreach(self, a): return {}
        def send_outreach(self, a, e): return {"sent": True}

    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", "/tmp/aos-i4/never-used.db")
    with pytest.raises(ProfileError):
        build_write_registry(crm=Port())
    governed = Port()
    governed.governed_by_outbound_boundary = True
    assert build_write_registry(crm=governed).get("crm.request_outreach_send") is not None
    monkeypatch.delenv("AGENTIC_OS_PROFILE")
    assert build_write_registry(crm=Port()).get("crm.request_outreach_send") is not None        # development keeps the old behaviour, which is what existing tests use


def test_no_product_gateway_registers_the_legacy_send_seam():
    """The mounted gateway (projects_api) never calls build_write_registry: the legacy seam is a library entry point only."""
    src = (PKG / "projects_api.py").read_text()
    assert "build_write_registry" not in src and "write_capabilities" not in src
