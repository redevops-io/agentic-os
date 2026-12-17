"""Language-neutral golden vectors for the delegation contracts (external principal, ceiling, grant, revocation).

A port reproduces these hashes, refusals and decisions from the same inputs, or it does not conform. Deterministic: no
clocks, no randomness. Copied from runtime-contracts golden/delegation.py (the generator of tests/fixtures/delegation_golden.json). The values are invented for the fixture.
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import replace

from agentic_os.agent_gateway.delegation_contract import (
    ConsentEvidence, DelegationCeiling, DelegationContractError, DelegationGrant, DelegationRevocation, ExternalPrincipal,
    PrincipalKind, check_mint, check_narrow, evaluate_delegation, may_approve,
)

HERE = pathlib.Path(__file__).parent
ACTIONS = ("retail.claim.add_evidence", "retail.claim.status", "retail.claim.submit", "retail.order.read_own")


def ceiling(**kw) -> DelegationCeiling:
    base = dict(ceiling_id="ceil-1", tenant="shop-1", actions=ACTIONS, max_lifetime_s=30 * 86400, max_calls=200,
                set_by="person-ops-1", issued_at="2026-12-01T00:00:00Z")
    base.update(kw)
    return DelegationCeiling(**base)


def grant(c: DelegationCeiling, **kw) -> DelegationGrant:
    base = dict(grant_id="g-1", tenant="shop-1", subject="cust-42", agent_client_id="assistant-app", ceiling_id=c.ceiling_id,
                ceiling_digest=c.content_hash, actions=ACTIONS,
                resources=(("customer_ref", ("cust-42",)), ("order_id", ("ord-1001", "ord-1002"))), max_calls=20,
                issued_at="2026-12-10T00:00:00Z", expires_at="2026-12-24T00:00:00Z",
                consent=ConsentEvidence("customer_session", "cust-42", "2026-12-09T23:59:00Z", "sess-7"),
                minted_by="delegation-service", max_amount_minor=50000, currency="EUR")
    base.update(kw)
    return DelegationGrant(**base)


def _refusal(fn) -> str:
    try:
        fn()
    except DelegationContractError as e:
        return e.code
    return "accepted"


def cases() -> dict:
    out: dict = {}
    c = ceiling()
    g = grant(c)
    out["ceiling_hash"] = {"why": "canonical ceiling; money movement forbidden", "hash": c.content_hash}
    out["grant_hash"] = {"why": "canonical grant bound to the ceiling digest", "hash": g.content_hash}
    p = ExternalPrincipal.for_grant(g)
    out["principal_hash"] = {"why": "a customer's agent is agent:dlg:<grant_id>, owned by the customer", "hash": p.content_hash,
                             "principal_id": p.principal_id, "kind": p.kind.value}
    out["tenant_agent_hash"] = {"why": "a tenant's own agent carries no delegation",
                                "hash": ExternalPrincipal("agent:support-bot", PrincipalKind.TENANT_AGENT, "shop-1", "support-bot").content_hash}
    out["revocation_hash"] = {"why": "append-only revocation record",
                              "hash": DelegationRevocation("g-1", "shop-1", "cust-42", "2026-12-12T00:00:00Z", "lost phone").content_hash}
    sv = ConsentEvidence("support_verified", "cust-42", "2026-12-09T23:59:00Z", "ticket-9", witnessed_by="person-support-3")
    out["support_verified_grant_hash"] = {"why": "support-verified consent names its witness", "hash": grant(c, consent=sv).content_hash}

    refusals = {
        "ceiling_without_money_ban": lambda: ceiling(forbidden=("billing.*",)),
        "ceiling_with_refund_action": lambda: ceiling(actions=ACTIONS + ("orders.refund",)),
        "ceiling_set_by_agent": lambda: ceiling(set_by="agent:ops-bot"),
        "grant_wildcard_action": lambda: grant(c, actions=("retail.claim.*",)),
        "grant_customer_not_bound": lambda: grant(c, resources=(("order_id", ("ord-1001",)),)),
        "grant_customer_other": lambda: grant(c, resources=(("customer_ref", ("cust-43",)),)),
        "grant_consent_by_other": lambda: grant(c, consent=ConsentEvidence("customer_session", "cust-43", "2026-12-09T23:59:00Z", "s")),
        "grant_minted_by_agent": lambda: grant(c, minted_by="agent:assistant-app"),
        "support_verified_without_witness": lambda: ConsentEvidence("support_verified", "cust-42", "2026-12-09T23:59:00Z", "t"),
        "support_verified_agent_witness": lambda: ConsentEvidence("support_verified", "cust-42", "2026-12-09T23:59:00Z", "t", "agent:x"),
        "support_verified_self_witness": lambda: ConsentEvidence("support_verified", "cust-42", "2026-12-09T23:59:00Z", "t", "cust-42"),
        "mint_by_agent": lambda: check_mint(g, c, requested_by="agent:dlg:g-1"),
        "mint_by_tenant_person": lambda: check_mint(g, c, requested_by="person-ops-1"),
        "mint_method_disabled": lambda: check_mint(grant(c2 := ceiling(consent_methods=("customer_session",)), consent=sv), c2,
                                                   requested_by="cust-42"),
        "mint_outside_ceiling": lambda: check_mint(grant(c, max_calls=500), c, requested_by="cust-42"),
        "mint_ceiling_changed": lambda: check_mint(g, ceiling(max_calls=199), requested_by="cust-42"),
        "narrow_widens_order": lambda: check_narrow(g, grant(c, grant_id="g-2", parent_grant_id="g-1", parent_digest=g.content_hash,
                                                             resources=(("customer_ref", ("cust-42",)), ("order_id", ("ord-1001", "ord-9")))),
                                                    c, requested_by="cust-42"),
        "narrow_by_stranger": lambda: check_narrow(g, grant(c, grant_id="g-2", parent_grant_id="g-1", parent_digest=g.content_hash),
                                                   c, requested_by="cust-43"),
        "narrow_ok_by_agent": lambda: check_narrow(g, grant(c, grant_id="g-2", parent_grant_id="g-1", parent_digest=g.content_hash,
                                                            actions=("retail.claim.status",), max_calls=5),
                                                   c, requested_by="agent:dlg:g-1"),
        "mint_ok": lambda: check_mint(g, c, requested_by="cust-42"),
    }
    for name, fn in refusals.items():
        out[f"refusal_{name}"] = {"why": name.replace("_", " "), "code": _refusal(fn)}

    gs = grant(c, consent=sv)
    for name, who in (("agent", "agent:support-bot"), ("customer", "cust-42"), ("witness", "person-support-3"),
                      ("other_person", "person-ops-2")):
        out[f"may_approve_{name}"] = {"why": f"approver is the {name.replace('_', ' ')}", "allowed": may_approve(gs, who)}

    now = "2026-12-12T00:00:00Z"
    args = {"customer_ref": "cust-42", "order_id": "ord-1001", "amount_minor": 1999}
    common = dict(tenant="shop-1", action="retail.claim.submit", arguments=args, now=now)
    for name, kw, cc, gg in (
        ("allowed", {}, c, g),
        ("revoked", {"revoked": True}, c, g),
        ("ceiling_revoked", {"ceiling_revoked": True}, c, g),
        ("tenant", {"tenant": "shop-2"}, c, g),
        ("ceiling_changed", {}, ceiling(max_calls=199), g),
        ("not_yet_valid", {"now": "2026-12-09T00:00:00Z"}, c, g),
        ("expired", {"now": "2026-12-24T00:00:00Z"}, c, g),
        ("forbidden", {"action": "orders.refund"}, c, g),
        ("action", {"action": "retail.claim.withdraw"}, c, g),
        ("other_customer", {"arguments": {**args, "customer_ref": "cust-43"}}, c, g),
        ("other_order", {"arguments": {**args, "order_id": "ord-2001"}}, c, g),
        ("missing_order", {"arguments": {"customer_ref": "cust-42"}}, c, g),
        ("list_partly_outside", {"arguments": {**args, "order_id": ["ord-1001", "ord-2001"]}}, c, g),
        ("amount_float", {"arguments": {**args, "amount_minor": 19.99}}, c, g),
        ("amount_over", {"arguments": {**args, "amount_minor": 50001}}, c, g),
        ("calls", {"calls_made": 20}, c, g),
    ):
        out[f"evaluate_{name}"] = {"why": f"evaluate_delegation: {name}",
                                   **evaluate_delegation(gg, cc, **{**common, **kw}).canonical_form()}
    return out


