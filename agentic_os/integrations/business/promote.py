"""Adapters between the four older copies of the business vocabulary and the promoted contracts
(``runtime_contracts.business``). Nothing here deletes or changes a legacy class: the legacy contracts, ``CanonicalEntity``,
``CanonicalObject`` and the direct publishers keep working until a replacement, a compatibility test and a migration test
have all passed (see ``docs/integrations/CONTRACTS.md``). These functions are the replacement and the compatibility.

=====================================  ===========================================================================
Legacy copy                            Promoted contract
=====================================  ===========================================================================
``business.contracts.BusinessObject``  ``runtime_contracts.business.BusinessObject`` family (amounts become ``Money``)
``business.contracts.Message``         ``runtime_contracts.protocol.interaction.InteractionEvent`` (no Message object)
``world.objects.CanonicalObject``      ``BusinessEntity`` (attributes become ``x-world`` extensions)
``integration.contracts.CanonicalEntity``  ``IdentityRecord`` (and, to seed the store, contact points and bindings)
=====================================  ===========================================================================

Round trips are exact on the business facts: ``from_promoted(to_promoted(x)).digest() == x.digest()``. What a conversion
cannot carry it refuses with :class:`MappingRefused` instead of dropping, and :func:`migrate_legacy_records` reports each
refusal with its reason.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, fields as dc_fields
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

try:
    import runtime_contracts.business as rcb
    from runtime_contracts.protocol.interaction import Channel, Direction, InteractionEvent, Modality
    from runtime_contracts.canonical import decimal_string
except ImportError as exc:                                   # pragma: no cover - depends on the installed release
    raise ImportError("agentic_os.integrations.business.promote needs a runtime-contracts release that includes "
                      "runtime_contracts.business") from exc

from . import contracts as L
from .entity_resolution import EntityMatch, ResolutionState as LadderState
from ...integration.contracts import CanonicalEntity, EntityType, ResolutionStatus
from ...world.objects import CanonicalObject


class MappingRefused(ValueError):
    """A legacy value that the promoted contract cannot hold. The message says which field and why."""


# ── provenance ──────────────────────────────────────────────────────────────────────────────────────────────
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def ms_to_instant(ms: int) -> str:
    """Epoch milliseconds as an ISO 8601 instant (``""`` for 0, which the legacy contract used for "unknown")."""
    if not ms:
        return ""
    d = _EPOCH + timedelta(milliseconds=int(ms))
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def instant_to_ms(value: str) -> int:
    if not value:
        return 0
    d = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value).astimezone(timezone.utc)
    return (d - _EPOCH) // timedelta(milliseconds=1)


def _prov_to(p: L.Provenance) -> rcb.Provenance:
    try:
        return rcb.Provenance(provider=p.provider, provider_ref=p.provider_ref, evidence_refs=tuple(p.evidence_refs),
                              observed_at=ms_to_instant(p.observed_at), known_at=ms_to_instant(p.known_at))
    except rcb.BusinessContractError as exc:
        raise MappingRefused(f"provenance: {exc}") from exc


def _prov_from(p: rcb.Provenance) -> L.Provenance:
    return L.Provenance(provider=p.provider, provider_ref=p.provider_ref, evidence_refs=tuple(p.evidence_refs),
                        observed_at=instant_to_ms(p.observed_at), known_at=instant_to_ms(p.known_at))


# ── money ───────────────────────────────────────────────────────────────────────────────────────────────────
def _money(cents: Any, currency: str, what: str) -> Optional[rcb.Money]:
    """``(amount_cents, currency)`` as Money. No currency and no amount is *absent*; an amount without a currency is refused."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise MappingRefused(f"{what}: {cents!r} is not an integer count of minor units")
    currency = currency.strip().upper()          # a provider such as Stripe says "usd"; the contract says "USD"
    if not currency:
        if cents == 0:
            return None
        raise MappingRefused(f"{what}: an amount of {cents} minor units with no currency")
    try:
        return rcb.Money(cents, currency)
    except rcb.BusinessContractError as exc:
        raise MappingRefused(f"{what}: {exc}") from exc


def _minor(m: Optional[rcb.Money]) -> int:
    return m.amount_minor if m is not None else 0


def _currency(*ms: Optional[rcb.Money]) -> str:
    cur = {m.currency for m in ms if m is not None}
    if len(cur) > 1:
        raise MappingRefused(f"two currencies in one legacy record: {sorted(cur)}")
    return cur.pop() if cur else ""


# ── the field tables ────────────────────────────────────────────────────────────────────────────────────────
# legacy class -> (promoted class, plain fields copied by name, money fields as (legacy cents, promoted name))
# The legacy ``currency`` field serves every money field of the record.
_SPEC: Dict[type, Tuple[type, Tuple[str, ...], Tuple[Tuple[str, str], ...]]] = {
    L.Party: (rcb.Party, ("kind_of", "name", "email", "external_ids"), ()),
    L.Customer: (rcb.Customer, ("name", "email", "account_ref"), ()),
    L.Account: (rcb.Account, ("name", "domain", "owner_ref"), ()),
    L.Contact: (rcb.Contact, ("email", "first_name", "last_name", "account_ref"), ()),
    L.Lead: (rcb.Lead, ("email", "name", "source", "status"), ()),
    L.Opportunity: (rcb.Opportunity, ("name", "account_ref", "stage", "close_date"), (("amount_cents", "amount"),)),
    L.InvoiceLine: (rcb.InvoiceLine, ("description", "quantity"), (("unit_amount_cents", "unit_amount"), ("amount_cents", "amount"))),
    L.Invoice: (rcb.Invoice, ("number", "customer_ref", "status", "issued_date", "due_date", "line_digests"),
                (("amount_cents", "amount"), ("amount_paid_cents", "amount_paid"))),
    L.Payment: (rcb.Payment, ("invoice_ref", "method", "status"), (("amount_cents", "amount"),)),
    L.Receivable: (rcb.Receivable, ("invoice_ref", "customer_ref", "days_overdue"), (("amount_outstanding_cents", "amount_outstanding"),)),
    L.Charge: (rcb.Charge, ("status", "payment_intent_ref", "refunded"),
               (("amount_cents", "amount"), ("amount_refunded_cents", "amount_refunded"))),
    L.Refund: (rcb.Refund, ("charge_ref", "status", "reason"), (("amount_cents", "amount"),)),
    L.Ticket: (rcb.Ticket, ("subject", "status", "priority", "requester_ref", "order_refs"), ()),
    L.Order: (rcb.Order, ("number", "customer_ref", "status", "item_count"), (("total_cents", "total"),)),
}
_REVERSE = {p: (l, plain, money) for l, (p, plain, money) in _SPEC.items()}

#: legacy ``KIND`` string -> legacy class, for reading a persisted ``to_dict()`` back.
LEGACY_KINDS: Dict[str, type] = {c.KIND: c for c in list(_SPEC) + [L.Message]}


def _plain(name: str, value: Any) -> Any:
    if name == "quantity":
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            raise MappingRefused("quantity: not a finite number")
        try:
            return decimal_string(repr(value) if isinstance(value, float) else str(value))
        except Exception as exc:
            raise MappingRefused(f"quantity: {exc}") from exc
    if name in ("external_ids",):
        return dict(value or {})
    if name in ("line_digests", "order_refs"):
        return tuple(value or ())
    return value


def to_promoted(obj: Any, *, tenant: str) -> Any:
    """A legacy business object as the promoted contract (a legacy ``Message`` becomes an ``InteractionEvent``).
    ``tenant`` is required: the legacy objects had none, and the promoted ones are tenant-scoped."""
    if isinstance(obj, L.Message):
        return message_to_interaction(obj, tenant=tenant)
    spec = _SPEC.get(type(obj))
    if spec is None:
        raise MappingRefused(f"{type(obj).__name__} is not a legacy business object")
    target, plain, money = spec
    kw: Dict[str, Any] = {n: _plain(n, getattr(obj, n)) for n in plain}
    currency = getattr(obj, "currency", "")
    for legacy_name, new_name in money:
        kw[new_name] = _money(getattr(obj, legacy_name), currency, legacy_name)
    try:
        return target(tenant=tenant, provenance=_prov_to(obj.prov), **kw)
    except rcb.BusinessContractError as exc:
        raise MappingRefused(f"{type(obj).__name__}: {exc}") from exc


def from_promoted(obj: Any) -> Any:
    """The legacy object for a promoted one (an ``InteractionEvent`` becomes a ``Message``). Refuses what the legacy class
    cannot hold: a vendor extension, a phone number, a consent reference, or two currencies in one record."""
    if isinstance(obj, InteractionEvent):
        return interaction_to_message(obj)
    spec = _REVERSE.get(type(obj))
    if spec is None:
        raise MappingRefused(f"{type(obj).__name__} has no legacy counterpart")
    legacy, plain, money = spec
    if obj.extensions:
        raise MappingRefused(f"{type(obj).__name__} carries vendor extensions; the legacy class has no place for them")
    for f in dc_fields(obj):
        if f.name in ("tenant", "provenance", "extensions") or f.name in plain or any(f.name == n for _, n in money):
            continue
        if getattr(obj, f.name) not in (None, "", ()):
            raise MappingRefused(f"{type(obj).__name__}.{f.name} has no legacy field")
    kw: Dict[str, Any] = {}
    for n in plain:
        v = getattr(obj, n)
        if n == "quantity":
            v = float(v)
        elif n == "external_ids":
            v = dict(v)
        kw[n] = v
    kw["prov"] = _prov_from(obj.provenance)
    amounts = [getattr(obj, new) for _, new in money]
    if money:
        for (legacy_name, new_name), m in zip(money, amounts):
            kw[legacy_name] = _minor(m)
        kw["currency"] = _currency(*amounts)
    return legacy(**kw)


# ── messages ────────────────────────────────────────────────────────────────────────────────────────────────
_DIGEST = "digest:"
_SOLO = "solo:"


def message_to_interaction(msg: L.Message, *, tenant: str) -> InteractionEvent:
    """A legacy ``Message`` as the one message model. The legacy ``snippet`` is the text (the legacy contract never held a
    body); a legacy message with no provider id is named by its content digest so the id is stable."""
    try:
        channel = Channel(msg.channel)
    except ValueError:
        raise MappingRefused(f"channel {msg.channel!r} is not in the interaction protocol's channels") from None
    ref = msg.prov.provider_ref
    if ref.startswith((_DIGEST, _SOLO)):
        raise MappingRefused("a provider ref may not start with the adapter's reserved prefixes")
    iid = ref or _DIGEST + msg.digest().split(":", 1)[1]
    direction = {"inbound": Direction.INBOUND, "outbound": Direction.OUTBOUND}.get(msg.direction)
    if direction is None and msg.direction != "unknown":
        raise MappingRefused(f"direction {msg.direction!r} is not inbound, outbound or unknown")
    counterparty = msg.from_ref if direction is Direction.INBOUND else (msg.to_refs[0] if direction is Direction.OUTBOUND and msg.to_refs else "")
    return InteractionEvent(
        interaction_id=iid, conversation_id=msg.thread_ref or _SOLO + iid, channel=channel, modality=Modality.TEXT,
        participant_ref=counterparty, text=msg.snippet, timestamp=ms_to_instant(msg.prov.known_at),
        provenance=msg.prov.provider, tenant=tenant, direction=direction, sender_ref=msg.from_ref,
        recipient_refs=tuple(msg.to_refs), subject=msg.subject, evidence_refs=tuple(msg.prov.evidence_refs),
        received_at=ms_to_instant(msg.prov.observed_at))


def interaction_to_message(ev: InteractionEvent) -> L.Message:
    """The legacy ``Message`` for an ``InteractionEvent``. Refuses what the legacy class has no field for (media, a
    transcript, a reply reference)."""
    for name in ("artifact_ref", "reply_to", "confidence"):
        if getattr(ev, name):
            raise MappingRefused(f"InteractionEvent.{name} has no legacy Message field")
    if ev.derived_artifact_refs or ev.modality is not Modality.TEXT:
        raise MappingRefused("only a text interaction converts to a legacy Message")
    ref = "" if ev.interaction_id.startswith(_DIGEST) else ev.interaction_id
    return L.Message(
        prov=L.Provenance(provider=ev.provenance, provider_ref=ref, evidence_refs=tuple(ev.evidence_refs),
                          observed_at=instant_to_ms(ev.received_at), known_at=instant_to_ms(ev.timestamp)),
        channel=ev.channel.value, thread_ref="" if ev.conversation_id.startswith(_SOLO) else ev.conversation_id,
        direction=ev.direction.value if ev.direction else "unknown", from_ref=ev.sender_ref, to_refs=tuple(ev.recipient_refs),
        subject=ev.subject, snippet=ev.text)


# ── world CanonicalObject ───────────────────────────────────────────────────────────────────────────────────
_WORLD = "x-world"


def canonical_object_to_entity(co: CanonicalObject, *, tenant: str) -> rcb.BusinessEntity:
    """A world ``CanonicalObject`` as a ``BusinessEntity``: its attributes ride as ``x-world`` extensions (scalars only,
    which is what rcv1 allowed there anyway), its canonical id as the ``world`` external id."""
    ext = []
    for k, v in co.attributes.items():
        if isinstance(v, float) or v is None or not isinstance(v, (str, int, bool)):
            raise MappingRefused(f"attribute {k!r} is a {type(v).__name__}; only strings, integers and booleans convert")
        ext.append((_WORLD, str(k), v))
    try:
        return rcb.BusinessEntity(
            tenant=tenant, of_kind=co.kind, name=co.label, external_ids={"world": co.canonical_id}, extensions=ext,
            provenance=rcb.Provenance(provider=co.provenance or "world", provider_ref=co.source_record_id, realism=co.realism))
    except rcb.BusinessContractError as exc:
        raise MappingRefused(f"CanonicalObject: {exc}") from exc


def entity_to_canonical_object(e: rcb.BusinessEntity) -> CanonicalObject:
    ids = dict(e.external_ids)
    if "world" not in ids:
        raise MappingRefused("the entity has no 'world' external id (it did not come from a CanonicalObject)")
    if any(x.namespace != _WORLD for x in e.extensions):
        raise MappingRefused("the entity carries extensions outside x-world; CanonicalObject has no place for them")
    return CanonicalObject(canonical_id=ids["world"], kind=e.of_kind, label=e.name,
                           attributes={x.name: x.value for x in e.extensions}, source_record_id=e.provenance.provider_ref,
                           provenance=e.provenance.provider, realism=e.provenance.realism)


# ── CanonicalEntity (the identity result of the older Entity Resolution Plane) ──────────────────────────────
def canonical_entity_to_record(ce: CanonicalEntity, *, tenant: str) -> rcb.IdentityRecord:
    """A legacy ``CanonicalEntity`` as an ``IdentityRecord``. Aliases stay aliases (they were free strings: anchors that
    may or may not be addresses); ``seed_arguments`` is what turns them into contact points when seeding a store."""
    try:
        return rcb.IdentityRecord(
            tenant=tenant, entity_id=ce.entity_id, kind=ce.entity_type.value, aliases=tuple(ce.aliases),
            bindings=tuple(ce.source_bindings), state=rcb.ResolutionState(ce.resolution_status.value),
            confidence=repr(float(ce.confidence)), evidence=tuple(ce.evidence))
    except rcb.BusinessContractError as exc:
        raise MappingRefused(f"CanonicalEntity: {exc}") from exc


def record_to_canonical_entity(rec: rcb.IdentityRecord) -> CanonicalEntity:
    if rec.contact_points:
        raise MappingRefused("CanonicalEntity has no contact points (only aliases); the record carries some")
    try:
        etype = EntityType(rec.kind)
    except ValueError:
        raise MappingRefused(f"kind {rec.kind!r} is not a legacy EntityType") from None
    return CanonicalEntity(entity_type=etype, aliases=tuple(rec.aliases), source_bindings=tuple(rec.bindings),
                           resolution_status=ResolutionStatus(rec.state.value), confidence=float(rec.confidence),
                           evidence=tuple(rec.evidence), entity_id=rec.entity_id)


def seed_arguments(ce: CanonicalEntity) -> Dict[str, Any]:
    """The ``observe`` arguments that seed an identity store from a legacy entity: each alias that normalises to an email,
    E.164 phone or channel-less key becomes a contact point; the rest are reported in ``rejected``."""
    points: List[rcb.ContactPoint] = []
    rejected: List[str] = []
    for a in ce.aliases:
        for make in (rcb.ContactPoint.email, rcb.ContactPoint.phone):
            try:
                points.append(make(a))
                break
            except rcb.ContactPointError:
                continue
        else:
            rejected.append(a)
    return {"points": points, "bindings": list(ce.source_bindings), "kind": "organization" if ce.entity_type in (
        EntityType.ORGANIZATION, EntityType.ACCOUNT) else "person", "rejected": rejected}


def match_state(m: EntityMatch) -> rcb.ResolutionState:
    """The resolution ladder's verdict in the shared vocabulary (the ladder has no ``conflicted``)."""
    return rcb.ResolutionState(m.state.value.lower())


# ── migration of persisted legacy records ───────────────────────────────────────────────────────────────────
def legacy_from_dict(d: Mapping[str, Any]) -> Any:
    """Read a persisted legacy ``BusinessObject.to_dict()`` back into its legacy class and check its digest."""
    cls = LEGACY_KINDS.get(d.get("kind", ""))
    if cls is None:
        raise MappingRefused(f"unknown legacy kind {d.get('kind')!r}")
    pv = dict(d.get("prov") or {})
    prov = L.Provenance(provider=pv.get("provider", ""), provider_ref=pv.get("provider_ref", ""),
                        evidence_refs=tuple(pv.get("evidence_refs", ())), observed_at=pv.get("observed_at", 0),
                        known_at=pv.get("known_at", 0))
    kw: Dict[str, Any] = {}
    for f in dc_fields(cls):
        if f.name == "prov" or f.name not in d:
            continue
        v = d[f.name]
        kw[f.name] = tuple(v) if isinstance(v, list) else v
    try:
        obj = cls(prov=prov, **kw)
    except TypeError as exc:
        raise MappingRefused(f"{d['kind']}: {exc}") from exc
    if d.get("digest") and d["digest"] != obj.digest():
        raise MappingRefused(f"{d['kind']}: the stored digest does not match the record's content")
    return obj


@dataclass(frozen=True)
class MigrationReport:
    converted: Tuple[Tuple[int, Any], ...]               # (index in the input, promoted object or InteractionEvent)
    rejected: Tuple[Tuple[int, str], ...]                # (index, reason)
    unresolved_line_digests: int = 0                     # invoice line references that were not in the batch

    @property
    def ok(self) -> bool:
        return not self.rejected


def migrate_legacy_records(records: Iterable[Mapping[str, Any]], *, tenant: str) -> MigrationReport:
    """Convert persisted legacy ``to_dict()`` records. A record that cannot convert is reported, never dropped silently and
    never aborts the others. An invoice's ``line_digests`` name legacy line digests; those whose line is in the same batch
    are rewritten to the promoted line's identity, the rest are kept as given and counted."""
    recs = list(records)
    legacy: List[Tuple[int, Any]] = []
    rejected: List[Tuple[int, str]] = []
    for i, d in enumerate(recs):
        try:
            legacy.append((i, legacy_from_dict(d)))
        except (MappingRefused, KeyError, TypeError, ValueError) as exc:
            rejected.append((i, str(exc)))
    line_map: Dict[str, str] = {}
    converted: List[Tuple[int, Any]] = []
    for i, o in legacy:
        if isinstance(o, L.InvoiceLine):
            try:
                p = to_promoted(o, tenant=tenant)
            except MappingRefused as exc:
                rejected.append((i, str(exc)))
                continue
            line_map[o.digest()] = p.identity()
            converted.append((i, p))
    unresolved = 0
    for i, o in legacy:
        if isinstance(o, L.InvoiceLine):
            continue
        try:
            if isinstance(o, L.Invoice):
                unresolved += sum(1 for x in o.line_digests if x not in line_map)
                o = L.Invoice(**{**{f.name: getattr(o, f.name) for f in dc_fields(o)},
                                 "line_digests": tuple(line_map.get(x, x) for x in o.line_digests)})
            converted.append((i, to_promoted(o, tenant=tenant)))
        except MappingRefused as exc:
            rejected.append((i, str(exc)))
    return MigrationReport(tuple(sorted(converted, key=lambda t: t[0])), tuple(sorted(rejected)), unresolved)
