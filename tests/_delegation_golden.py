"""Language-neutral golden vectors for the delegation contracts (external principal, ceiling, grant, revocation).

A port reproduces these hashes, refusals and decisions from the same inputs, or it does not conform. Deterministic: no
clocks, no randomness. Copied from runtime-contracts golden/delegation.py (the generator of tests/fixtures/delegation_golden.json). The values are invented for the fixture.
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import replace

from runtime_contracts.protocol.security import PrincipalRef

from agentic_os.agent_gateway.delegation_contract import (
    ConsentEvidence, DelegationCeiling, DelegationContractError, DelegationGrant, DelegationRevocation, ExternalPrincipal,
    PrincipalKind, ceiling_from_record, check_mint, check_narrow, evaluate_delegation, grant_from_record, is_money_action, may_approve,
    may_revoke, revocation_from_record,
)

#: names that move money however they are spelled: every ceiling and every grant refuses each one
MONEY_NAMES = ("BILLING.REFUND", "Payments.charge", "retail.Refund.create", "refund.issue", "retail.claim.issue_refund",
               "retail.order.cash_payout", "payout.create", "transfer.funds", "retail.claim.wire_transfer", "retail.payments.capture",
               "billing", "payments", "orders.pay", "retail.claim.store_credit", "retail.claim.reimburse", "retail.claim.settle",
               "retail.claim.compensate", "retail.order.cashback", "retail.claim.rebate", "retail.claim.issue_voucher",
               "retail.claim.issue_giftcard", "retail.claim.goodwill_gesture", "retail.claim.send_funds", "retail.claim.make_whole",
               "retail.claim.settlement", "retail.claim.reimbursement",
               # other words, spellings and languages
               "retail.claim.remboursement", "retail.claim.erstattung", "retail.claim.reembolso", "retail.claim.rimborso",
               "retail.claim.vergutung", "retail.claim.dedommagement", "retail.claim.indemnify", "retail.claim.indemnity",
               "retail.claim.indemnisation", "retail.claim.restitution", "retail.claim.restitute", "retail.claim.repay",
               "retail.claim.repayment", "retail.claim.payback", "retail.claim.pay_back", "retail.claim.money_back", "retail.claim.moneyback",
               "retail.claim.gift_card", "retail.claim.coupon", "retail.claim.discount_code", "retail.claim.reimb", "retail.claim.refnd",
               "retail.claim.r3fund", "retail.claim.send_money", "retail.claim.sendmoney", "retail.claim.paid", "retail.claim.make_good",
               "retail.claim.makegood", "retail.claim.make-whole", "retail.claim.MakeWhole", "retail.claim.award", "retail.claim.top_up",
               "retail.claim.topup", "retail.claim.deposit", "retail.claim.cashout", "retail.claim.balance_adjust",
               "retail.claim.adjust_balance", "retail.claim.write_off", "retail.claim.writeoff", "retail.claim.waive_fee",
               "retail.claim.pagar", "retail.claim.zahlung", "retail.claim.paiement", "retail.claim.pagamento", "retail.claim.reintegro",
               "retail.claim.devolucion", "retail.claim.ruckzahlung", "retail.claim.rueckerstattung", "retail.claim.remboursement_client",
               "orders.sendPay", "retail.claim.p4yout")
#: money names that are not identifiers (accented): checked by is_money_action only (a ceiling refuses them as invalid anyway)
MONEY_TEXT = ("retail.claim.Rückzahlung", "retail.claim.devolución", "retail.claim.Vergütung", "retail.claim.dédommagement", "orders.páy")
#: neighbours that move no money and must stay allowed
NOT_MONEY = ("retail.claim.withdraw", "retail.claim.fundamental_check", "retail.catalog.display", "retail.claim.replay_status",
             "retail.order.track_parcel", "retail.loyalty.rewards", "retail.claim.attach_photo", "retail.claim.history")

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
        # identifiers are whole values: a trailing newline is not part of an id
        "grant_id_trailing_newline": lambda: grant(c, grant_id="g-nl\n"),
        "witness_trailing_newline": lambda: ConsentEvidence("support_verified", "cust-42", "2026-12-09T23:59:00Z", "t", "cust-42\n"),
        "grant_money_action": lambda: grant(c, actions=("retail.claim.issue_refund",)),
        # narrowing: a subset in every respect, inside what the parent has left
        "narrow_rewrites_consent": lambda: check_narrow(g, grant(c, grant_id="g-2", parent_grant_id="g-1", parent_digest=g.content_hash,
                                                                 consent=sv), c, requested_by="agent:dlg:g-1"),
        "narrow_refills_used_calls": lambda: check_narrow(g, grant(c, grant_id="g-2", parent_grant_id="g-1", parent_digest=g.content_hash),
                                                          c, requested_by="agent:dlg:g-1", parent_calls_used=3),
        "narrow_within_calls_left": lambda: check_narrow(g, grant(c, grant_id="g-2", parent_grant_id="g-1", parent_digest=g.content_hash,
                                                                  max_calls=17), c, requested_by="agent:dlg:g-1", parent_calls_used=3),
        "narrow_starts_earlier": lambda: check_narrow(g, grant(c, grant_id="g-2", parent_grant_id="g-1", parent_digest=g.content_hash,
                                                               issued_at="2026-12-09T23:59:30Z"), c, requested_by="cust-42"),
        "narrow_same_expiry": lambda: check_narrow(g, grant(c, grant_id="g-2", parent_grant_id="g-1", parent_digest=g.content_hash,
                                                            expires_at=g.expires_at), c, requested_by="cust-42"),
        "narrow_later_expiry": lambda: check_narrow(g, grant(c, grant_id="g-2", parent_grant_id="g-1", parent_digest=g.content_hash,
                                                             expires_at="2026-12-24T00:00:01Z"), c, requested_by="cust-42"),
        "narrow_same_id": lambda: check_narrow(g, grant(c, parent_grant_id="g-1", parent_digest=g.content_hash), c, requested_by="cust-42"),
        # boundaries
        "mint_lifetime_at_ceiling_max": lambda: check_mint(grant(c, expires_at="2027-01-09T00:00:00Z"), c, requested_by="cust-42"),
        "mint_lifetime_over_ceiling_max": lambda: check_mint(grant(c, expires_at="2027-01-09T00:00:01Z"), c, requested_by="cust-42"),
        "mint_calls_at_ceiling_max": lambda: check_mint(grant(c, max_calls=200), c, requested_by="cust-42"),
        "mint_calls_over_ceiling_max": lambda: check_mint(grant(c, max_calls=201), c, requested_by="cust-42"),
        "grant_currency_lower_case": lambda: grant(c, currency="eur"),
        "grant_negative_cap": lambda: grant(c, max_amount_minor=-1),
        # a reader refuses any version it does not know
        "unknown_grant_version": lambda: grant_from_record({**g.canonical_form(), "version": "delegation-grant/v2"}),
        "unknown_ceiling_version": lambda: ceiling_from_record({**c.canonical_form(), "version": "delegation-ceiling/v2"}),
        "unknown_revocation_version": lambda: revocation_from_record(
            {**DelegationRevocation("g-1", "shop-1", "cust-42", "2026-12-12T00:00:00Z").canonical_form(), "version": "delegation-revocation/v0"}),
        "known_grant_version": lambda: grant_from_record(g.canonical_form()),
    }
    for name in MONEY_NAMES:
        refusals[f"ceiling_money_{name}"] = lambda name=name: ceiling(actions=ACTIONS + (name,))
        out[f"money_{name}"] = {"why": f"{name} moves money", "money": is_money_action(name)}
    for name in MONEY_TEXT:
        out[f"money_{name}"] = {"why": f"{name} moves money", "money": is_money_action(name)}
    for name in ACTIONS + NOT_MONEY:
        out[f"money_{name}"] = {"why": f"{name} moves no money", "money": is_money_action(name)}
    for name, fn in refusals.items():
        out[f"refusal_{name}"] = {"why": name.replace("_", " "), "code": _refusal(fn)}

    gs = grant(c, consent=sv)
    for name, who in (("agent", "agent:support-bot"), ("customer", "cust-42"), ("witness", "person-support-3"),
                      ("other_person", "person-ops-2"), ("customer_other_case", "Cust-42"), ("witness_padded", " person-support-3"),
                      ("agent_upper_case", "AGENT:support-bot")):
        out[f"may_approve_{name}"] = {"why": f"approver is the {name.replace('_', ' ')}", "allowed": may_approve(gs, who)}

    for name, who, role in (("customer", PrincipalRef("cust-42", "user", "shop-1"), ""),
                            ("agent_itself", PrincipalRef("agent:dlg:g-1", "agent", "shop-1"), ""),
                            ("other_customer_same_tenant", PrincipalRef("cust-43", "user", "shop-1"), ""),
                            ("person_with_role", PrincipalRef("person-ops-1", "user", "shop-1"), "merchant_operator"),
                            ("person_without_role", PrincipalRef("person-ops-1", "user", "shop-1"), ""),
                            ("person_blank_role", PrincipalRef("person-ops-1", "user", "shop-1"), "  "),
                            ("person_asserting_roles", PrincipalRef("person-ops-1", "user", "shop-1", roles=("merchant_admin",)), ""),
                            ("person_other_tenant", PrincipalRef("person-ops-1", "user", "shop-2"), "merchant_operator"),
                            ("customer_other_tenant", PrincipalRef("cust-42", "user", "shop-2"), ""),
                            ("foreign_agent", PrincipalRef("agent:support-bot", "agent", "shop-1"), "merchant_operator"),
                            ("agent_as_user", PrincipalRef("agent:support-bot", "user", "shop-1"), "merchant_operator")):
        out[f"may_revoke_{name}"] = {"why": f"revoked by the {name.replace('_', ' ')}", "allowed": may_revoke(g, who, role=role)}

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
        # boundaries
        ("at_issued_at", {"now": g.issued_at}, c, g),
        ("at_expires_at", {"now": g.expires_at}, c, g),
        ("amount_at_cap", {"arguments": {**args, "amount_minor": 50000}}, c, g),
        ("amount_negative", {"arguments": {**args, "amount_minor": -1}}, c, g),
        ("amount_missing_where_required", {"arguments": {"customer_ref": "cust-42", "order_id": "ord-1001"}, "amount_required": True}, c, g),
        ("amount_missing_not_required", {"arguments": {"customer_ref": "cust-42", "order_id": "ord-1001"}}, c, g),
        ("amount_under_another_name", {"arguments": {**args, "requestedAmount": 99999}}, c, g),
        ("resource_shadow_key", {"arguments": {**args, "Customer_Ref": "cust-43"}}, c, g),
        ("customer_ref_as_list", {"arguments": {**args, "customer_ref": ["cust-42"]}}, c, g),
        ("money_action_any_case", {"action": "Billing.Refund"}, c, g),
        ("calls_last_one", {"calls_made": 19}, c, g),
        # two faults at once: the first in the fixed order names the reason
        ("order_revoked_before_ceiling_revoked", {"revoked": True, "ceiling_revoked": True}, c, g),
        ("order_ceiling_revoked_before_tenant", {"ceiling_revoked": True, "tenant": "shop-2"}, c, g),
        ("order_tenant_before_ceiling_changed", {"tenant": "shop-2"}, ceiling(max_calls=199), g),
        ("order_ceiling_changed_before_not_yet_valid", {"now": "2026-12-09T00:00:00Z"}, ceiling(max_calls=199), g),
        ("order_not_yet_valid_before_forbidden", {"now": "2026-12-09T00:00:00Z", "action": "orders.refund"}, c, g),
        ("order_expired_before_forbidden", {"now": "2026-12-24T00:00:00Z", "action": "orders.refund"}, c, g),
        ("order_forbidden_before_action", {"action": "retail.claim.refund_request"}, c, g),
        ("order_action_before_resource", {"action": "retail.claim.withdraw", "arguments": {**args, "customer_ref": "cust-43"}}, c, g),
        ("order_resource_before_amount", {"arguments": {**args, "customer_ref": "cust-43", "amount_minor": 50001}}, c, g),
        ("order_amount_before_calls", {"arguments": {**args, "amount_minor": 50001}, "calls_made": 20}, c, g),
    ):
        out[f"evaluate_{name}"] = {"why": f"evaluate_delegation: {name}",
                                   **evaluate_delegation(gg, cc, **{**common, **kw}).canonical_form()}
    return out


