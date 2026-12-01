"""Integration phase I-3: the data an approval card carries for an external communication.

FIXTURE-TESTED. Nothing is sent and no provider is contacted; recipients are synthetic.
"""
from __future__ import annotations

import json

import pytest

from agentic_os.agent_gateway import CapabilityKind, CapabilityManifest, GatewayPrincipal, GatewayRequest, RiskTier
from agentic_os.agent_gateway.approvals import InboxApprovalStore
from agentic_os.integration.approval_card import CARD_SCHEMA, ExternalCommsCards, build_card, mask_subject
from agentic_os.integration.standing_authorization import MODE_SHADOW
from agentic_os.overlays import Principal
from runtime_contracts.integration import ConnectivityMode

from tests.test_integration_standing_authorization import PEOPLE, T, Clock, World, binding

CARD_KEYS = {"schema", "kind", "as_of", "operation", "channel", "recipient", "message_class", "binding", "cost", "window", "template", "consent",
             "provider_policy", "standing_authorization", "blocking", "warnings", "sendable_as_it_stands"}


@pytest.fixture
def w(tmp_path):
    return World(tmp_path, Clock())


def test_the_card_has_a_stable_shape_with_cost_window_consent_and_binding(w):
    card = build_card(w.guard, w.effect(cost=0, cost_declared=True, grant_id=""))
    assert set(card) == CARD_KEYS and card["schema"] == CARD_SCHEMA and card["kind"] == "external_communication"
    assert set(card["binding"]) >= {"binding_id", "provider", "mode", "environment", "holder_kind", "authority_fingerprint", "known"}
    assert set(card["cost"]) == {"estimate_minor", "currency", "metered_by", "estimate_known", "source"}
    assert set(card["window"]) >= {"applies", "in_window", "window_hours", "outside_window_rule"}
    assert set(card["template"]) == {"class", "required", "status"}
    assert set(card["consent"]) >= {"status", "reason", "purpose", "channel"}
    assert set(card["provider_policy"]) >= {"allowed", "code", "restricted", "policy_version"}
    assert card["binding"]["mode"] == "direct" and card["binding"]["provider"] == "whatsapp_business" and card["binding"]["environment"] == "production"
    assert card["window"] == {"applies": True, "in_window": True, "window_hours": 24, "outside_window_rule": "template_only", "opt_in_required": True}
    assert card["consent"]["status"] == "granted" and card["consent"]["reason"] == "granted"
    assert card["template"] == {"class": None, "required": False, "status": "not_required"}
    assert card["sendable_as_it_stands"] is True and card["blocking"] == [] and card["standing_authorization"] is None
    json.dumps(card)                                                           # plain data a UI can take as it is


def test_the_recipient_is_masked_and_never_carried_whole(w):
    e = w.effect(grant_id="")
    card = build_card(w.guard, e)
    assert e.subject not in json.dumps(card) and card["recipient"]["display"] == mask_subject(e.subject)
    assert mask_subject("jane.doe@example.org") == "j***@example.org"
    assert len(card["recipient"]["digest"]) == 16


def test_outside_the_window_a_template_is_required_and_its_status_is_not_assumed(w):
    old = w.clock.t - 3 * 24 * 3600
    card = build_card(w.guard, w.effect(last_inbound_at=old, grant_id=""))
    assert card["window"]["in_window"] is False and card["template"]["status"] == "required_missing"
    assert "template_required" in card["blocking"] and card["sendable_as_it_stands"] is False
    with_t = build_card(w.guard, w.effect(last_inbound_at=old, template_class="utility", grant_id=""))
    assert with_t["template"] == {"class": "utility", "required": True, "status": "unknown"}
    assert "template_status_unverified" in with_t["warnings"] and with_t["blocking"] == []
    ok = build_card(w.guard, w.effect(last_inbound_at=old, template_class="utility", grant_id=""), template_status="approved")
    assert ok["template"]["status"] == "approved" and ok["warnings"] == []
    paused = build_card(w.guard, w.effect(last_inbound_at=old, template_class="utility", grant_id=""), template_status="paused")
    assert "template_paused" in paused["blocking"]
    assert build_card(w.guard, w.effect(template_class="utility", grant_id=""), template_status="made-up")["template"]["status"] == "unknown"


def test_consent_status_is_shown_and_blocks(w):
    e = w.effect(subject=PEOPLE[52], grant_id="")                    # nobody recorded this person's consent
    card = build_card(w.guard, e)
    assert card["consent"]["status"] == "refused" and card["consent"]["reason"] == "no_record" and "consent_no_record" in card["blocking"]
    w.consent.grant(T, PEOPLE[52], "whatsapp", "appointment", source="form", evidence_ref="f")
    assert build_card(w.guard, e)["consent"]["status"] == "granted"
    w.consent.suppress(T, PEOPLE[52], "whatsapp", reason="STOP", source="inbound_message", evidence_ref="m")
    card = build_card(w.guard, e)
    assert card["consent"]["reason"] == "suppressed" and "consent_suppressed" in card["blocking"]


def test_cost_estimate_and_its_source(w):
    declared = build_card(w.guard, w.effect(cost=35, grant_id=""))["cost"]
    assert declared == {"estimate_minor": 35, "currency": "USD", "metered_by": "provider", "estimate_known": True, "source": "declared by the sender"}
    unknown = build_card(w.guard, w.effect(cost=0, cost_declared=False, grant_id=""))
    assert unknown["cost"]["estimate_known"] is False and unknown["cost"]["source"] == "none stated" and "cost_unknown" in unknown["warnings"]


def test_the_connection_is_shown_whatever_its_mode_and_no_mode_is_special(tmp_path):
    w = World(tmp_path, Clock())
    for bid, mode in (("b-self", ConnectivityMode.SELF_HOSTED), ("b-managed", ConnectivityMode.MANAGED)):
        w.bindings.put(binding(bid, mode=mode, cost_model_ref="terms/managed-1" if mode is ConnectivityMode.MANAGED else ""), actor="owner")
    cards = {m: build_card(w.guard, w.effect(binding_id=b, grant_id="")) for m, b in (("direct", "b-direct"), ("self_hosted", "b-self"), ("managed", "b-managed"))}
    assert {m: c["binding"]["mode"] for m, c in cards.items()} == {"direct": "direct", "self_hosted": "self_hosted", "managed": "managed"}
    assert cards["managed"]["binding"]["holder_kind"] == "managed_service" and cards["managed"]["binding"]["cost_model_ref"] == "terms/managed-1"
    assert cards["direct"]["binding"]["cost_model_ref"] is None
    # consent captured through the direct binding does not silently hold for the others: the card says so
    assert cards["managed"]["consent"]["status"] == "refused" and cards["managed"]["consent"]["reason"] == "binding_changed"
    assert all(c["window"]["window_hours"] == 24 for c in cards.values())                      # the provider's own rules apply in every mode


def test_an_unknown_binding_blocks(w):
    card = build_card(w.guard, w.effect(binding_id="b-nowhere", grant_id=""))
    assert card["binding"]["known"] is False and "unknown_binding" in card["blocking"] and card["provider_policy"]["code"] == "no_binding"


def test_the_card_shows_whether_a_standing_authorization_would_cover_it(w):
    w.register()
    covered = build_card(w.guard, w.effect())
    assert covered["standing_authorization"] == {"policy_id": "p1", "covered": True, "code": "ok", "shadow": False, "would_allow": None, "reason": None}
    never = build_card(w.guard, w.effect(message_class="discount"))
    assert never["standing_authorization"]["covered"] is False and never["standing_authorization"]["code"] == "standing_never_automatic"
    w.standing.set_mode(T, "p1", MODE_SHADOW, actor="owner")
    sh = build_card(w.guard, w.effect())["standing_authorization"]
    assert sh["covered"] is False and sh["shadow"] is True and sh["would_allow"] is True


def test_rendering_a_card_reserves_and_records_nothing(w):
    w.register()
    e = w.effect()
    for _ in range(5):
        build_card(w.guard, e)
    assert w.authority.ledger.used(f"standing/{T}/p1") == {}
    assert w.store.decisions(T, "p1") == []
    with w.quota._db.tx() as c:
        assert c.execute("SELECT COUNT(*) FROM quota_events").fetchone()[0] == 0


# ── the inbox ────────────────────────────────────────────────────────────────────────────────────────
SEND = CapabilityManifest("chat.message.send", "Send a message", CapabilityKind.DIRECT, permissions=("chat.write",), risk_tier=RiskTier.CONSEQUENTIAL,
                          side_effecting=True)


def request(w, **args):
    a = {"binding_id": "b-direct", "provider": "whatsapp_business", "operation": "chat.message.send", "subject": w.person(), "channel": "whatsapp",
         "purpose": "appointment", "last_inbound_at": w.clock.t - 60, "cost_minor": 20}
    a.update(args)
    return GatewayRequest(GatewayPrincipal(Principal("agent", "service", ("chat.write",), T)), "chat.message.send", a, idempotency_key="k-1")


def test_a_parked_approval_request_carries_the_card(w):
    store = InboxApprovalStore(card_provider=ExternalCommsCards(w.guard))
    req = request(w)
    assert store.is_satisfied(req, SEND) is False
    item = store.pending()[0]
    assert item["card"]["schema"] == CARD_SCHEMA and item["card"]["cost"]["estimate_minor"] == 20 and item["card"]["binding"]["mode"] == "direct"
    assert item["card"]["consent"]["status"] == "granted" and item["card"]["window"]["in_window"] is True
    assert store.get(item["id"])["card"] == item["card"]


def test_a_request_that_is_not_an_external_communication_has_no_card(w):
    store = InboxApprovalStore(card_provider=ExternalCommsCards(w.guard))
    req = GatewayRequest(GatewayPrincipal(Principal("agent", "service", (), T)), "crm.contact.upsert", {"name": "x"})
    store.is_satisfied(req, SEND)
    assert "card" not in store.pending()[0]


def test_a_failing_card_provider_never_blocks_the_request(w):
    def boom(request, manifest):
        raise RuntimeError("the consent store is unreachable")

    store = InboxApprovalStore(card_provider=boom)
    req = request(w)
    assert store.is_satisfied(req, SEND) is False
    item = store.pending()[0]
    assert "card" not in item and item["status"] == "pending"
    store.approve(item["id"], by="owner")
    assert store.is_satisfied(req, SEND) is True                                             # the same request, now approved, runs


def test_without_a_provider_the_inbox_view_is_unchanged(w):
    store = InboxApprovalStore()
    store.is_satisfied(request(w), SEND)
    assert set(store.pending()[0]) == {"id", "capability", "subject", "tenant", "tier", "status", "decided_by", "expires_at", "consumed"}
