"""Owner requirements 5 and 6: W1 works with direct (customer credentials), self-hosted and managed connections, with no commercial connectivity service, and
switching a connection preserves the workflow definition and the business context while the previous execution authority does not follow.

FIXTURE-TESTED (simulators). Nothing here knows of Easy Integrations or any partner: ``managed`` is a value of a binding.
"""
from __future__ import annotations

import json
import pathlib
import re

import pytest

pytest.importorskip("agentic_os.user_context", reason="W1 qualification reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from agentic_os.integration import w1 as w1mod   # noqa: E402
from agentic_os.integration.w1 import DEFINITION   # noqa: E402
from agentic_os.user_context import UserContextStore   # noqa: E402
from runtime_contracts.integration import ConnectivityMode, HolderKind   # noqa: E402
from tests.outbound_world import T, crm_grant   # noqa: E402
from tests.w1_world import W1World, add_binding, lead_body   # noqa: E402

CRITERION = {"id": "budget", "label": "Budget at least 5000", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True}
ROOT = pathlib.Path(__file__).resolve().parents[1]


def make(tmp_path, name="w"):
    w = W1World(tmp_path / name)
    ctx = UserContextStore(str(tmp_path / (name + "-ctx")))
    ctx.add({"kind": "convention", "key": "qualify.criteria", "value": CRITERION}, actor="owner")
    ctx.add({"kind": "convention", "key": "qualify.criteria", "value": {"id": "postcode", "label": "Gave a delivery postcode", "when": {"field": "postcode", "op": "!=", "value": ""},
                                                                          "weight": 1, "required": False}}, actor="owner")
    ctx.add({"kind": "preference", "key": "comms.tone", "value": "warm and brief"}, actor="owner")
    w.use_context(ctx)
    return w


# ═══ 5. interchangeable connectivity modes ═══════════════════════════════════════════════════════════
CRM_MODES = [("direct", ConnectivityMode.DIRECT, HolderKind.CUSTOMER), ("self_hosted", ConnectivityMode.SELF_HOSTED, HolderKind.OPERATOR),
             ("managed", ConnectivityMode.MANAGED, HolderKind.MANAGED_SERVICE)]


def run_lead(tmp_path, mode, holder, n):
    w = make(tmp_path, f"w-{mode.value}")
    add_binding(w, "b-crm-x", "twenty", mode, holder_kind=holder, **({"cost_model_ref": "terms/managed-1"} if mode is ConnectivityMode.MANAGED else {}))
    w.w1.set_route(T, "crm", "b-crm-x", actor="owner")
    gid = crm_grant(w, "g-x", "b-crm-x")
    w.standing_policy("p-lead")
    w.build_worker(crm_grant_id=gid, standing_policy_id="p-lead")
    w.post(lead_body(n, fields={"postcode": None}))
    w.work()
    lead = w.lead_by_n(n)
    return w, lead


@pytest.mark.parametrize("label,mode,holder", CRM_MODES, ids=[m[0] for m in CRM_MODES])
def test_the_same_workflow_runs_unchanged_against_a_direct_a_self_hosted_and_a_managed_crm_connection(tmp_path, label, mode, holder):
    w, lead = run_lead(tmp_path, mode, holder, 5)
    assert lead["state"] == "contacted" and lead["person_ref"] and lead["opp_ref"]
    assert [p["emails"]["primaryEmail"] for p in w.backend.people()] == ["lead5@example.invalid"] and len(w.backend.opportunities()) == 1
    crm = [e for e in w.w1.timeline(T, lead["lead_id"]) if e["kind"] == "crm_person"][0]["detail"]["receipt"]
    assert crm["state"] == "sent" and crm["authority"] == {"kind": "terms_grant", "id": "g-x"}


def test_the_receipts_of_the_three_modes_differ_only_in_what_names_the_connection(tmp_path):
    out = {}
    for label, mode, holder in CRM_MODES:
        w, lead = run_lead(tmp_path, mode, holder, 6)
        rc = w.receipt(dict(binding_id="b-crm-x", idempotency_key=f"w1-{lead['lead_id']}-person"))
        out[label] = {k: v for k, v in rc.items() if k not in ("effect_id", "binding_id", "provider_ref", "as_of", "idempotency_key", "content_digest", "log", "entry_point", "principal")}
    assert out["direct"] == out["self_hosted"] == out["managed"]


def test_a_workflow_may_mix_modes_one_per_role(tmp_path):
    w = make(tmp_path)
    add_binding(w, "b-mail-m", "gmail", ConnectivityMode.MANAGED, holder_kind=HolderKind.MANAGED_SERVICE, cost_model_ref="terms/managed-mail")
    w.w1.set_route(T, "messaging.email", "b-mail-m", actor="owner")           # a managed messaging connection, a self-hosted CRM
    w.cfg.consent_binding = {"email": "b-mail-m"}
    w.standing_policy("p-m", binding_id="b-mail-m")
    gid = crm_grant(w)
    w.build_worker(crm_grant_id=gid, standing_policy_id="p-m", consent_binding={"email": "b-mail-m"})
    w.post(lead_body(7, fields={"postcode": None}))
    w.work()
    lead = w.lead_by_n(7)
    assert lead["state"] == "contacted"
    fu = w.w1.followups(T)[0]
    assert fu["args"]["binding_id"] == "b-mail-m" and fu["receipt"]["authority"] == {"kind": "standing_policy", "id": "p-m"}
    assert {b.mode.value for b in (w.bindings.get(T, "b-mail-m"), w.bindings.get(T, "b-crm"))} == {"managed", "self_hosted"}


def test_the_definition_and_the_workflow_code_name_capabilities_and_roles_never_a_mode_or_a_service():
    text = json.dumps(DEFINITION)
    assert not re.search(r"direct|self_hosted|managed|easy|redevops\.io|binding", text, re.I)
    assert {s["capability"] for s in DEFINITION["steps"]} == {"crm.person.upsert", "crm.opportunity.create", "comms.send", "crm.opportunity.update_stage"}
    for rel in ("integration/w1.py", "integration/outbound.py", "agent_gateway/outbound_capabilities.py", "integration/adapters.py"):
        src = (ROOT / "agentic_os" / rel).read_text()
        assert not re.search(r"easy[ _-]?integrations|redevops\.io|ConnectivityMode\.(DIRECT|MANAGED|SELF_HOSTED)|\.mode\s*(==|is)\s", src, re.I), rel


def test_a_binding_is_never_chosen_for_the_caller_and_no_fallback_to_a_metered_one_happens(tmp_path):
    from agentic_os.integration.bindings import AmbiguousBinding, select_binding
    w = make(tmp_path)
    add_binding(w, "b-crm-managed", "twenty", ConnectivityMode.MANAGED, holder_kind=HolderKind.MANAGED_SERVICE, cost_model_ref="terms/m")
    with pytest.raises(AmbiguousBinding):
        select_binding(w.bindings, T, "twenty")                              # a self-hosted and a managed connection: the caller must name one
    w.secrets.d.pop("ref/b-crm")
    w.cfg.crm_grant_id = crm_grant(w)
    w.build_worker(crm_grant_id=w.cfg.crm_grant_id)
    w.post(lead_body(8))
    w.work()
    assert w.lead_by_n(8)["person_ref"] == "" and w.backend.people() == []        # its credential is gone: nothing silently moved to the managed connection
    assert w.w1.route(T, "crm") == "b-crm"


# ═══ 6. switching connections ════════════════════════════════════════════════════════════════════════
def test_switching_connections_keeps_the_definition_and_the_business_context_and_voids_what_was_authorized(tmp_path):
    w = make(tmp_path)
    gid = crm_grant(w)
    w.standing_policy("p-old")                                                 # a standing policy for the old messaging connection
    w.build_worker(crm_grant_id=gid, standing_policy_id="")                    # follow-ups wait for a person
    w.post(lead_body(10, fields={"postcode": "AB1"}))
    w.work()
    lead_before = w.lead_by_n(10)
    assert lead_before["state"] == "qualified"
    [prop] = w.sidekick.proposals()
    w.boundary.approve(T, prop["effect_id"], approver="person:owner")           # approved, but not yet sent: a queued approval on the OLD connection
    ctx_before = [e.to_dict() if hasattr(e, "to_dict") else repr(e) for e in w.ctx_store.list()]
    definition_before = json.dumps(DEFINITION, sort_keys=True)
    timeline_before = w.w1.timeline(T, lead_before["lead_id"])

    # the owner switches both roles to other connections (messaging: managed; CRM: direct), by naming them
    add_binding(w, "b-mail-new", "gmail", ConnectivityMode.MANAGED, holder_kind=HolderKind.MANAGED_SERVICE, cost_model_ref="terms/m-mail")
    add_binding(w, "b-crm-new", "twenty", ConnectivityMode.DIRECT)
    w.w1.set_route(T, "messaging.email", "b-mail-new", actor="person:owner")
    w.w1.set_route(T, "crm", "b-crm-new", actor="person:owner")
    assert w.w1.route_history(T, "crm") == ["b-crm", "b-crm-new"]

    # PRESERVED: the definition, the business records, the qualification, the person's own context
    assert json.dumps(DEFINITION, sort_keys=True) == definition_before
    assert w.w1.lead(lead_before["lead_id"]) == lead_before and w.w1.timeline(T, lead_before["lead_id"]) == timeline_before
    assert [e.to_dict() if hasattr(e, "to_dict") else repr(e) for e in w.ctx_store.list()] == ctx_before

    # INVALIDATED 1: the approval a person gave is for the old connection's effect; the queued request is superseded, never sent on either
    fu = w.w1.followup(prop["followup_id"])
    r = w.worker.dispatch(fu["id"], protocol="scheduler")
    assert r["state"] == "superseded" and r["code"] == "route_changed"
    assert w.backend.messages() == []
    # the same text on the new connection is a new effect that needs its own approval
    a_new = dict(fu["args"], binding_id="b-mail-new")
    assert w.send(a_new).status.value == "pending_approval"
    # INVALIDATED 2: the standing policy for the old connection answers binding_changed on the new one, and the CRM terms grant does too
    assert w.send(dict(a_new, idempotency_key="k-sw-1", grant_id="p-old")).output["code"] == "consent_binding_changed"        # consent is read first: it was captured on the old connection
    crm = dict(binding_id="b-crm-new", email="z@example.invalid", first="Z", last="Z", idempotency_key="k-sw-2", grant_id=gid)
    assert w.call("crm.person.upsert", crm).output["code"].startswith("grant_")
    assert [p["emails"]["primaryEmail"] for p in w.backend.people()] == ["lead10@example.invalid"]       # only the original lead, written on the old connection before the switch
    # INVALIDATED 3: consent captured under the old connection does not carry to the new one without an explicit carry-over
    who = lead_before["email"]
    d = w.guard.consent.check(T, who, "email", "service", binding_id="b-mail-new")
    assert d.allowed is False and "binding" in d.reason
    assert w.consent.carry_over(T, "b-mail", "b-mail-new", actor="person:owner", evidence_ref="owner-email-2027-01-15")
    assert w.guard.consent.check(T, who, "email", "service", binding_id="b-mail-new").allowed is True
    assert w.send(dict(a_new, idempotency_key="k-sw-1b", grant_id="p-old")).output["code"] == "standing_binding_changed"       # with consent carried over, the policy still does not follow
    # ... and a carried-over consent still does not authorize anything by itself: a fresh approval or a new policy on the new connection is needed
    a_svc = dict(w.args("k-sw-3", subject=who, binding_id="b-mail-new"))
    assert w.send(a_svc).status.value == "pending_approval"
    w.approve(a_svc)
    assert w.send(a_svc).output["state"] == "sent" and len(w.backend.messages()) == 1
    # a revocation or suppression is never scoped to a connection: it holds on both
    w.consent.suppress(T, who, "email", reason="asked to stop", source="inbound_stop", evidence_ref="reply-1")
    assert w.guard.consent.check(T, who, "email", "service", binding_id="b-mail").allowed is False
    assert w.guard.consent.check(T, who, "email", "service", binding_id="b-mail-new").allowed is False


def test_a_fresh_policy_written_for_the_new_connection_works_and_the_old_policy_stays_dead_for_it(tmp_path):
    w = make(tmp_path)
    w.standing.directory = w.directory                                          # recipients by a fixed list: this test has no W1 lead behind the address
    w.standing_policy("p-old")
    add_binding(w, "b-mail-2", "gmail", ConnectivityMode.SELF_HOSTED, holder_kind=HolderKind.OPERATOR)
    w.consent.grant(T, "lead1@example.invalid", "email", "service", source="web_form", evidence_ref="f", captured_via="b-mail-2")
    a = dict(binding_id="b-mail-2", subject="lead1@example.invalid", channel="email", purpose="service", message_class="missing_info_request", body="Postcode?",
             idempotency_key="k-new-1", grant_id="p-old")
    assert w.send(a).output["code"] == "standing_binding_changed"
    w.standing_policy("p-new", binding_id="b-mail-2")
    assert w.send(dict(a, idempotency_key="k-new-2", grant_id="p-new")).output["state"] == "sent"
    assert int(w.authority.ledger.used(f"standing/{T}/p-new").get("g0:calls", 0)) == 1 and int(w.authority.ledger.used(f"standing/{T}/p-old").get("g0:calls", 0)) == 0
