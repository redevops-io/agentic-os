"""The adapters between the four older copies of the business vocabulary and the promoted contracts: round trips, refusals
that say why, a migration of persisted legacy shapes, and the legacy classes left exactly as they were."""
from __future__ import annotations

import json

import pytest

import agentic_os.integrations.business.contracts as L
from agentic_os.integration.contracts import CanonicalEntity, EntityType, ResolutionStatus
from agentic_os.integration.identity import EntityResolutionPlane
from agentic_os.integration.identity_graph import open_identity_store
from agentic_os.integrations.business import promote as P
from agentic_os.integrations.business.entity_resolution import EntityQuery, resolve_entity
from agentic_os.world.objects import CanonicalObject
import runtime_contracts.business as B
from runtime_contracts.protocol.interaction import Channel, Direction, InteractionEvent

TENANT = "acme"


def _pv(ref="r-1", **kw):
    base = dict(provider="twenty", provider_ref=ref, evidence_refs=("evid/1",), observed_at=1_700_000_000_123, known_at=1_699_999_000_000)
    base.update(kw)
    return L.Provenance(**base)


def _samples():
    pv = _pv
    return {
        "party": L.Party(prov=pv(), kind_of="organization", name="Acme", email="info@acme.example", external_ids={"lei": "L-1", "crm": "c9"}),
        "customer": L.Customer(prov=pv(), name="Pat", email="pat@example.org", account_ref="a-1"),
        "account": L.Account(prov=pv(), name="Acme", domain="acme.example", owner_ref="u-1"),
        "contact": L.Contact(prov=pv(), email="pat@example.org", first_name="Pat", last_name="Doe", account_ref="a-1"),
        "lead": L.Lead(prov=pv(), email="pat@example.org", name="Pat", source="web", status="new"),
        "opportunity": L.Opportunity(prov=pv(), name="Roof", account_ref="a-1", stage="proposal", amount_cents=125_000, currency="USD",
                                     close_date="2026-12-15"),
        "invoice_line": L.InvoiceLine(prov=pv(), description="Labour", quantity=2.5, unit_amount_cents=4000, amount_cents=10_000, currency="USD"),
        "invoice": L.Invoice(prov=pv(), number="INV-1", customer_ref="c-1", amount_cents=10_000, amount_paid_cents=2500, currency="USD",
                             status="open", issued_date="2026-11-01", due_date="2026-12-01", line_digests=("sha256:aa",)),
        "payment": L.Payment(prov=pv(), invoice_ref="INV-1", amount_cents=2500, currency="USD", method="card", status="succeeded"),
        "receivable": L.Receivable(prov=pv(), invoice_ref="INV-1", customer_ref="c-1", amount_outstanding_cents=7500, currency="USD",
                                   days_overdue=3),
        "charge": L.Charge(prov=pv(), amount_cents=2500, currency="USD", status="succeeded", payment_intent_ref="pi_1", refunded=True,
                           amount_refunded_cents=500),
        "refund": L.Refund(prov=pv(), charge_ref="ch_1", amount_cents=500, currency="USD", status="succeeded", reason="requested"),
        "ticket": L.Ticket(prov=pv(), subject="Leak", status="open", priority="high", requester_ref="pat", order_refs=("o-1", "o-2")),
        "order": L.Order(prov=pv(), number="O-1", customer_ref="c-1", total_cents=9900, currency="USD", status="paid", item_count=3),
        "empty_money": L.Opportunity(prov=pv(), name="No amount"),                       # no amount and no currency: absent, not zero
        "zero_with_currency": L.Payment(prov=pv(), amount_cents=0, currency="EUR"),
        "no_provider_ref": L.Customer(prov=L.Provenance(provider="gmail", observed_at=0, known_at=0), name="x"),
    }


# ── round trips ──
@pytest.mark.parametrize("name", sorted(_samples()))
def test_a_legacy_object_survives_the_round_trip(name):
    o = _samples()[name]
    p = P.to_promoted(o, tenant=TENANT)
    assert isinstance(p, B.BusinessObject) and p.tenant == TENANT
    back = P.from_promoted(p)
    assert back == o and back.digest() == o.digest() and back.to_dict() == o.to_dict()


def test_the_promoted_object_has_a_kind_of_the_shared_vocabulary_and_money_in_minor_units():
    p = P.to_promoted(_samples()["opportunity"], tenant=TENANT)
    assert p.entity_kind.value == "opportunity" and p.amount == B.Money(125_000, "USD")
    assert P.to_promoted(_samples()["empty_money"], tenant=TENANT).amount is None
    assert P.to_promoted(_samples()["charge"], tenant=TENANT).amount_refunded == B.Money(500, "USD")
    assert P.to_promoted(_samples()["invoice_line"], tenant=TENANT).quantity == "2.5"
    assert P.to_promoted(_samples()["lead"], tenant=TENANT).entity_kind.value == "lead"


def test_promoted_identity_ignores_which_provider_said_it_and_when():
    a = P.to_promoted(_samples()["lead"], tenant=TENANT)
    other = L.Lead(prov=_pv("zzz", provider="hubspot", observed_at=5), email="pat@example.org", name="Pat", source="web", status="new")
    assert P.to_promoted(other, tenant=TENANT).identity() == a.identity()
    assert P.to_promoted(_samples()["lead"], tenant="other").identity() != a.identity()


def test_a_lower_case_currency_from_a_provider_is_normalised_on_the_way_in():
    c = L.Charge(prov=_pv(), amount_cents=100, currency="usd", status="succeeded")           # what the Stripe normaliser produces
    p = P.to_promoted(c, tenant=TENANT)
    assert p.amount == B.Money(100, "USD") and P.from_promoted(p).currency == "USD"


# ── refusals say why ──
def test_what_the_promoted_contract_cannot_hold_is_refused_not_dropped():
    with pytest.raises(P.MappingRefused, match="no currency"):
        P.to_promoted(L.Payment(prov=_pv(), amount_cents=500, currency=""), tenant=TENANT)
    with pytest.raises(P.MappingRefused, match="currency"):
        P.to_promoted(L.Payment(prov=_pv(), amount_cents=5, currency="DOLLARS"), tenant=TENANT)
    with pytest.raises(P.MappingRefused, match="not an integer"):
        P.to_promoted(L.Payment(prov=_pv(), amount_cents=5.5, currency="USD"), tenant=TENANT)
    with pytest.raises(P.MappingRefused, match="provenance"):
        P.to_promoted(L.Customer(prov=_pv(provider="Twenty CRM")), tenant=TENANT)
    with pytest.raises(P.MappingRefused):
        P.to_promoted(L.Opportunity(prov=_pv(), close_date="15/12/2026"), tenant=TENANT)
    with pytest.raises(P.MappingRefused, match="not a legacy business object"):
        P.to_promoted(object(), tenant=TENANT)


def test_a_promoted_object_with_more_than_the_legacy_class_can_hold_is_refused_on_the_way_back():
    base = dict(tenant=TENANT, provenance=B.Provenance("twenty", "r"))
    with pytest.raises(P.MappingRefused, match="extensions"):
        P.from_promoted(B.Lead(**base, extensions=[("x-twenty", "k", "v")]))
    with pytest.raises(P.MappingRefused, match="phone"):
        P.from_promoted(B.Lead(**base, phone="+14155550100"))
    with pytest.raises(P.MappingRefused, match="consent_refs"):
        P.from_promoted(B.Lead(**base, consent_refs=("rcv1:" + "0" * 64,)))
    with pytest.raises(P.MappingRefused, match="no legacy counterpart"):
        P.from_promoted(B.Campaign(**base, name="n", channel="email", purpose="marketing"))
    with pytest.raises(P.MappingRefused, match="two currencies"):
        P.from_promoted(B.Charge(**base, amount=B.Money(1, "USD"), amount_refunded=B.Money(1, "EUR")))


# ── messages: one model ──
def _msg(**kw):
    base = dict(prov=L.Provenance("gmail", "m-1", ("evid/m1",), 1_700_000_000_500, 1_700_000_000_000), channel="email", thread_ref="th-1",
                direction="inbound", from_ref="pat@example.org", to_refs=("sales@acme.example", "cc@acme.example"), subject="Quote",
                snippet="Could you send a quote")
    base.update(kw)
    return L.Message(**base)


def test_a_legacy_message_becomes_an_interaction_event_and_back():
    m = _msg()
    e = P.to_promoted(m, tenant=TENANT)
    assert isinstance(e, InteractionEvent) and e.channel is Channel.EMAIL and e.direction is Direction.INBOUND
    assert (e.tenant, e.conversation_id, e.sender_ref, e.text, e.subject) == (TENANT, "th-1", "pat@example.org", "Could you send a quote", "Quote")
    assert e.participant_ref == "pat@example.org" and e.recipient_refs == ("sales@acme.example", "cc@acme.example")
    back = P.from_promoted(e)
    assert back == m and back.digest() == m.digest()


@pytest.mark.parametrize("kw", [dict(direction="outbound"), dict(direction="unknown"), dict(thread_ref=""), dict(channel="whatsapp"),
                                dict(prov=L.Provenance("gmail", "", (), 0, 0)), dict(subject="", to_refs=())])
def test_message_round_trip_edge_cases(kw):
    m = _msg(**kw)
    assert P.from_promoted(P.to_promoted(m, tenant=TENANT)) == m


def test_a_message_without_a_provider_id_is_named_by_its_content_and_stays_stable():
    m = _msg(prov=L.Provenance("gmail", "", (), 0, 0))
    a, b = P.to_promoted(m, tenant=TENANT), P.to_promoted(m, tenant=TENANT)
    assert a.interaction_id == b.interaction_id and a.interaction_id.startswith("digest:") and a.content_hash == b.content_hash


def test_a_channel_outside_the_protocol_and_media_are_refused():
    with pytest.raises(P.MappingRefused, match="channel"):
        P.to_promoted(_msg(channel="carrier_pigeon"), tenant=TENANT)
    with pytest.raises(P.MappingRefused):
        P.to_promoted(_msg(direction="sideways"), tenant=TENANT)
    with pytest.raises(P.MappingRefused):
        P.to_promoted(_msg(prov=L.Provenance("gmail", "digest:x")), tenant=TENANT)
    e = P.to_promoted(_msg(), tenant=TENANT)
    from dataclasses import replace
    with pytest.raises(P.MappingRefused, match="reply_to"):
        P.from_promoted(replace(e, reply_to="i0"))
    from runtime_contracts.protocol.interaction import Modality
    with pytest.raises(P.MappingRefused):
        P.from_promoted(replace(e, modality=Modality.AUDIO))


# ── CanonicalObject (world) ──
def test_a_canonical_object_becomes_a_business_entity_and_back():
    co = CanonicalObject(canonical_id="cust-acme", kind="customer", label="Acme Roofing",
                         attributes={"name": "Acme Roofing", "amount": 12000, "email": "a@acme.example", "paid": True},
                         source_record_id="rec-7", provenance="finance-bench", realism="SEEDED-DEMO")
    e = P.canonical_object_to_entity(co, tenant=TENANT)
    assert isinstance(e, B.BusinessEntity) and e.entity_kind.value == "customer" and e.provenance.realism == "SEEDED-DEMO"
    assert {(x.namespace, x.name): x.value for x in e.extensions}[("x-world", "amount")] == 12000
    assert P.entity_to_canonical_object(e) == co
    assert B.BusinessObject.from_dict(json.loads(json.dumps(e.to_dict()))) == e


def test_canonical_object_refusals():
    with pytest.raises(P.MappingRefused, match="float"):
        P.canonical_object_to_entity(CanonicalObject("c", "customer", "x", {"score": 0.5}, provenance="w"), tenant=TENANT)
    with pytest.raises(P.MappingRefused):
        P.canonical_object_to_entity(CanonicalObject("c", "customer", "x", {"a": [1]}, provenance="w"), tenant=TENANT)
    with pytest.raises(P.MappingRefused):
        P.canonical_object_to_entity(CanonicalObject("c", "not-a-kind", "x", {}, provenance="w"), tenant=TENANT)
    other = B.BusinessEntity(tenant=TENANT, provenance=B.Provenance("w"), of_kind="customer")
    with pytest.raises(P.MappingRefused, match="world"):
        P.entity_to_canonical_object(other)


# ── CanonicalEntity (entity resolution plane) ──
def test_a_canonical_entity_becomes_an_identity_record_and_back():
    ce = CanonicalEntity(entity_type=EntityType.PERSON, aliases=("pat@example.org", "Pat Doe"), source_bindings=(("res_a", "p-1"), ("res_b", "c-9")),
                         resolution_status=ResolutionStatus.CONFLICTED, confidence=0.4, evidence=("e1", "e2"), entity_id="ent_1")
    rec = P.canonical_entity_to_record(ce, tenant=TENANT)
    assert rec.state is B.ResolutionState.CONFLICTED and rec.confidence == "0.4" and rec.kind == "person"
    back = P.record_to_canonical_entity(rec)
    assert (back.entity_type, back.aliases, back.resolution_status, back.confidence, back.evidence, back.entity_id) == \
           (ce.entity_type, ce.aliases, ce.resolution_status, ce.confidence, ce.evidence, ce.entity_id)
    assert set(back.source_bindings) == set(ce.source_bindings)            # the record keeps them sorted


@pytest.mark.parametrize("status", list(ResolutionStatus))
@pytest.mark.parametrize("etype", list(EntityType))
def test_every_legacy_status_and_type_has_a_counterpart(status, etype):
    ce = CanonicalEntity(entity_type=etype, resolution_status=status, confidence=1.0, entity_id="ent_x")
    assert P.record_to_canonical_entity(P.canonical_entity_to_record(ce, tenant=TENANT)).resolution_status is status


def test_seeding_a_store_from_a_legacy_entity_reads_addresses_from_aliases(tmp_path):
    ce = CanonicalEntity(entity_type=EntityType.PERSON, aliases=("Pat@Example.org", "+1 415 555 0100", "Pat Doe"),
                         source_bindings=(("res_a", "p-1"),), resolution_status=ResolutionStatus.RESOLVED, confidence=1.0)
    args = P.seed_arguments(ce)
    assert args["rejected"] == ["Pat Doe"]
    s = open_identity_store(str(tmp_path / "i.db"))
    r = s.observe(TENANT, **args)
    assert r.state == "created" and r.rejected == ("Pat Doe",)
    assert s.find(TENANT, B.ContactPoint.phone("+14155550100")) == r.entity_id and s.find_binding(TENANT, "res_a", "p-1") == r.entity_id
    s.close()


def test_the_resolution_plane_feeds_a_store_without_changing_it(tmp_path):
    plane = EntityResolutionPlane()
    ce = plane.ingest(CanonicalEntity(entity_type=EntityType.PERSON, aliases=("pat@example.org",), source_bindings=(("res_a", "1"),),
                                      resolution_status=ResolutionStatus.RESOLVED, confidence=1.0))
    s = open_identity_store(str(tmp_path / "i.db"))
    for e in plane.active():
        s.observe(TENANT, **{k: v for k, v in P.seed_arguments(e).items()})
    assert len(plane.active()) == 1 and plane.get(ce.entity_id) == ce
    assert len(s.entities(TENANT)) == 1
    s.close()


# ── the ladder, in the shared vocabulary, and with phone ──
def test_the_ladders_verdicts_map_onto_the_shared_resolution_states():
    m = resolve_entity(EntityQuery(email="a@x.org"), [L.Contact(prov=_pv("c1"), email="a@x.org")])
    assert P.match_state(m) is B.ResolutionState.RESOLVED
    assert P.match_state(resolve_entity(EntityQuery(email="zz@x.org"), [])) is B.ResolutionState.UNRESOLVED


def test_a_phone_is_an_exact_rung_below_resolved_and_changes_nothing_when_unused():
    class C:
        phone = "+14155550100"
        name = email = domain = ""
        external_ids: dict = {}
    m = resolve_entity(EntityQuery(phone="+14155550100"), [C()])
    assert m.matched_on == "phone" and m.state.value == "PROBABLE" and not m.may_drive_action()
    assert resolve_entity(EntityQuery(phone="+14155550199"), [C()]).state.value == "UNRESOLVED"
    # legacy objects have no phone attribute: the ladder behaves as before for them
    assert resolve_entity(EntityQuery(email="a@x.org"), [L.Contact(prov=_pv("c1"), email="a@x.org")]).matched_on == "email"


# ── migration of persisted legacy shapes ──
def _persisted():
    objs = list(_samples().values()) + [_msg()]
    return [json.loads(json.dumps(o.to_dict())) for o in objs]


def test_every_persisted_legacy_shape_migrates():
    recs = _persisted()
    report = P.migrate_legacy_records(recs, tenant=TENANT)
    assert report.ok and len(report.converted) == len(recs)
    kinds = {type(o).__name__ for _, o in report.converted}
    assert {"Party", "Customer", "Account", "Contact", "Lead", "Opportunity", "InvoiceLine", "Invoice", "Payment", "Receivable",
            "Charge", "Refund", "Ticket", "Order", "InteractionEvent"} <= kinds
    # every converted business object reads back from its own dict
    for _, o in report.converted:
        if isinstance(o, B.BusinessObject):
            assert B.BusinessObject.from_dict(json.loads(json.dumps(o.to_dict()))) == o


def test_a_legacy_record_whose_digest_does_not_match_is_rejected_with_its_index():
    recs = _persisted()
    recs[3]["first_name"] = "tampered"                      # index 3 is the contact
    r = P.migrate_legacy_records(recs, tenant=TENANT)
    assert [i for i, _ in r.rejected] == [3] and "digest" in r.rejected[0][1] and len(r.converted) == len(recs) - 1


def test_rejections_do_not_abort_the_batch_and_say_why():
    recs = _persisted()
    recs.append({"kind": "crm.mystery", "prov": {"provider": "x"}})
    recs.append(json.loads(json.dumps(L.Payment(prov=_pv(), amount_cents=7, currency="").to_dict())))
    recs.append(json.loads(json.dumps(_msg(channel="carrier_pigeon").to_dict())))
    r = P.migrate_legacy_records(recs, tenant=TENANT)
    reasons = dict(r.rejected)
    assert "unknown legacy kind" in reasons[len(recs) - 3] and "no currency" in reasons[len(recs) - 2] and "channel" in reasons[len(recs) - 1]
    assert len(r.converted) == len(recs) - 3


def test_invoice_lines_in_the_same_batch_are_rewritten_to_the_promoted_line_identity():
    line, inv = _samples()["invoice_line"], _samples()["invoice"]
    inv = L.Invoice(**{**inv.__dict__, "line_digests": (line.digest(), "sha256:missing")})
    r = P.migrate_legacy_records([json.loads(json.dumps(inv.to_dict())), json.loads(json.dumps(line.to_dict()))], tenant=TENANT)
    got = {type(o).__name__: o for _, o in r.converted}
    assert got["Invoice"].line_digests == (got["InvoiceLine"].identity(), "sha256:missing") and r.unresolved_line_digests == 1


def test_migrated_objects_feed_the_identity_graph(tmp_path):
    legacy = [L.Customer(prov=_pv("cu-1"), name="Pat", email="Pat@example.org"),
              L.Contact(prov=_pv("co-1", provider="chatwoot"), email="pat@example.org", first_name="Pat", last_name="Doe"),
              L.Lead(prov=_pv("le-1", provider="hubspot"), email="PAT@example.org", name="Pat Doe"),
              L.Customer(prov=_pv("cu-2"), name="Sam", email="sam@example.org")]
    r = P.migrate_legacy_records([json.loads(json.dumps(o.to_dict())) for o in legacy], tenant=TENANT)
    s = open_identity_store(str(tmp_path / "i.db"))
    states = [s.observe_object(TENANT, o).state for _, o in r.converted]
    assert states == ["created", "attached", "attached", "created"]          # the address is the key; each provider's id is bound
    pat = s.find(TENANT, B.ContactPoint.email("pat@example.org"))
    assert {s.find_binding(TENANT, "twenty", "cu-1"), s.find_binding(TENANT, "chatwoot", "co-1"),
            s.find_binding(TENANT, "hubspot", "le-1")} == {pat}
    assert len(s.entities(TENANT)) == 2
    s.close()


# ── nothing legacy was removed or changed ──
def test_the_legacy_surface_is_intact():
    import agentic_os.integrations.business as biz
    for n in ("BusinessObject", "Party", "Customer", "Account", "Contact", "Lead", "Opportunity", "Message", "Invoice", "InvoiceLine",
              "Payment", "Receivable", "Charge", "Refund", "Ticket", "Order", "Provenance", "resolve_entity", "EntityQuery"):
        assert hasattr(biz, n), n
    from agentic_os.integration import contracts, identity
    assert hasattr(contracts, "CanonicalEntity") and hasattr(identity, "EntityResolutionPlane")
    from agentic_os.world import objects
    assert hasattr(objects, "CanonicalObject") and hasattr(objects, "canonical_from_entity")
    assert L.Lead(prov=_pv()).KIND == "crm.lead" and L.Message.KIND == "comms.message"
