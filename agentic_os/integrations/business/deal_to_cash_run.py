"""Deal-to-cash — the governed run: read HubSpot, reconcile, and execute APPROVED write-backs with independent read-back.

:mod:`.deal_to_cash` decides what is wrong and drafts what to do about it. This module is the part that touches providers:

  * :class:`HubSpotDealSource` reads closed-won deals (and their contacts, companies, line items, HubSpot invoices and commerce payments)
    through an adapter (anything shaped like ``redevops_connectors`` ``HubSpotAdapter``: :class:`~agentic_os.integrations.execution.AdapterPort`),
    normalizes them to canonical objects, and tags every read with its provider data-use label.
  * :class:`DealToCashExecutor` executes one proposal, and only if: an approval for that EXACT content exists; the connector capability is
    usable; the provider data-use gate allows the call and the export into the customer's system; and the idempotency store has not seen
    the key. It runs the write under a content-bound :class:`~agentic_os.integrations.execution.GovernedEnvelope`, then READS THE OBJECT
    BACK with a separate GET and compares it with what was intended. Provider success is not real success: a write the read-back cannot
    confirm is HELD, a mismatch is REFUTED, and neither is reported as done.

Learning is OFF. Nothing here feeds an outcome back into any ranking, and the gate would refuse it
(``check_learning`` -> DENY for HubSpot, see ``provider_data_use.yaml``). The approval queue is held in process memory; the receipts this
module returns carry ids, digests and verdicts, not field values.

Restarts and uncertain outcomes. Execution state lives in a :class:`~.deal_to_cash_journal.DealToCashJournal` (the kernel's durable,
hash-chained event log when given a path; process memory otherwise). The key is claimed before anything is sent and ``sent`` is flushed
before the request leaves. After a restart (or any answer-less write) the executor therefore knows three different things apart:
(a) a VERIFIED write: replayed, nothing sent; (b) a write that was sent and never confirmed: NEVER sent again on suspicion, it is looked up
(read-back) and either confirmed as done (``RECOVERED_VERIFIED``), established as not done by a completed lookup after a quiet period
(then and only then a new attempt), or refused (``REFUSED_UNRESOLVED``) until a person resolves it with evidence; (c) nothing was sent
(``planned`` only, or a definite 4xx refusal): a new attempt is safe. Approval binding is checked first on every path, so a replay needs the
same person-approved content as the original, and the read-back is a separate GET on every path.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from agentic_os._platform.files import append_line as _append_line, fsync_enabled
from agentic_os.integrations.execution import GovernedEnvelope

from .capabilities import ConnectorCapabilityStatus, connector_capability
from .contracts import BusinessObject, Contact, Payment, Provenance
from .data_use import Tagged
from .data_use_gate import DataUseDenied, DataUseGate
from .deal_to_cash_journal import (  # noqa: E402
    DealToCashJournal, JournalError, FAILED as J_FAILED, HELD as J_HELD, NOT_EXECUTED as J_NOT_EXECUTED, REFUTED as J_REFUTED, VERIFIED as J_VERIFIED)
from .deal_to_cash import (
    KIND_DEAL_UPDATE, KIND_INVOICE_DRAFT, KIND_NOTE, KIND_TASK, Deal, DealFinding, InvoiceRecord, ProposalConfig,
    WritebackProposal, followups_for_overdue, propose_writebacks, reconcile_deals)
from .hubspot_authz import HubSpotAuthorizationDenied
from .hubspot_principal_store import KIND_EVIDENCE, KIND_RECEIPT, PrincipalTag, minimal_receipt
from .normalize import normalize
from .receipts import VerificationState, to_action_receipt

PROVIDER = "hubspot"
CHANNEL = "rest"                        # the governed integration identity; the MCP channel is not used (it acts as the signed-in user)
WRITEBACK_PROPERTIES = ("redevops_payment_status", "redevops_invoice_ref", "redevops_exception")


# ── approvals + idempotency ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Approval:
    """A person's approval of ONE proposal's exact content. It does not carry over to an edited proposal."""
    proposal_id: str
    content_digest: str
    approver: str
    decision_id: str = ""


class IdempotencyStore(Protocol):
    def get(self, key: str) -> Optional[str]: ...
    def put(self, key: str, provider_ref: str) -> None: ...


class InMemoryIdempotencyStore:
    def __init__(self) -> None:
        self._d: Dict[str, str] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[str]:
        with self._lock:
            return self._d.get(key)

    def put(self, key: str, provider_ref: str) -> None:
        with self._lock:
            self._d[key] = provider_ref


class FileIdempotencyStore(InMemoryIdempotencyStore):
    """Survives a restart. Holds only ``key -> typed provider reference`` (no field values, no names, no amounts)."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = Path(path)
        if self._path.exists():
            for line in self._path.read_text().splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self._d[rec["key"]] = rec["ref"]

    def put(self, key: str, provider_ref: str) -> None:
        super().put(key, provider_ref)
        _append_line(self._path, json.dumps({"key": key, "ref": provider_ref}, sort_keys=True), fsync=fsync_enabled())


# ── the data-use context ────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class DataUseContext:
    """What the code attests at the enforcement points. ``customer_authorised`` is True only when the customer connected their HubSpot
    account through the Connect flow (OAuth consent or a private app they created): it is deliberately not defaulted."""
    gate: DataUseGate
    customer_authorised: bool = False
    extra_conditions: FrozenSet[str] = frozenset()
    #: a ``hubspot_authz.HubSpotAccess``. When present it DECIDES ``customer_authorised_connection`` (the flag above is ignored): the condition is attested
    #: only while that connection, workload and principal are authorized (and the connection is not being disconnected), and the source and the
    #: executor read and write through the access's own adapter, as the principal it names.
    authorization: Any = None

    def conditions(self, *, human_approved: bool = False) -> FrozenSet[str]:
        c = {"application_purpose_only", "internal_business_purpose_only"} | set(self.extra_conditions)
        attested = self.authorization.customer_authorised if self.authorization is not None else self.customer_authorised
        if attested:
            c.add("customer_authorised_connection")
        if human_approved:
            c.add("human_approved")
        return frozenset(c)


# ── source ──────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class EvidenceBundle:
    objects: Tuple[BusinessObject, ...] = ()
    tags: Tuple[Tagged, ...] = ()               # one label per read: what the derived findings and proposals inherit
    notes: Tuple[str, ...] = ()                 # honest caveats: truncated search, payments scope missing, no currency ...
    calls: int = 0
    identity: Mapping[str, str] = field(default_factory=dict)   # who this was read as (principal, agent, mode, connection: ids only); {} for a legacy read

    def extend(self, other: "EvidenceBundle") -> "EvidenceBundle":
        """Add evidence from another system (e.g. the billing provider's invoices and payments, tagged by the caller)."""
        return EvidenceBundle(self.objects + other.objects, self.tags + other.tags, self.notes + other.notes, self.calls + other.calls, dict(self.identity))


class HubSpotDealSource:
    def __init__(self, adapter: Any, ctx: DataUseContext, *, default_currency: str = "", allow_unverified: Iterable[str] = (),
                 max_deals: int = 500, cache: bool = False) -> None:
        """With ``ctx.authorization`` (a ``HubSpotAccess``) every call is authorized first, is made through the access's adapter (pass ``adapter=None`` or
        that same adapter) and must report the identity it acted as; ``cache=True`` also holds the read in the access's principal-scoped store and serves it
        only to the principal it was read for (or one with provable equal-or-greater access)."""
        self._access = getattr(ctx, "authorization", None)
        if self._access is not None:
            if adapter is not None and adapter is not self._access.adapter:
                raise ValueError("a source with an authorization reads through that authorization's own adapter, not another one")
            adapter = self._access.adapter
        self._a, self._ctx, self._cache = adapter, ctx, bool(cache)
        self._default_currency = default_currency
        self._allow = frozenset(allow_unverified)
        self._max = max_deals
        self._calls = 0

    def _run(self, capability: str, request: Mapping[str, Any]):
        cap = connector_capability(PROVIDER, capability)
        if not cap.permitted(opted_in=capability in self._allow):
            raise CapabilityNotUsable(f"{PROVIDER}.{capability}: {cap.why_not_permitted()}")
        if self._access is not None:
            self._access.require()                      # the authorization mode / workload / principal rule, with its own clear reason, BEFORE the data-use gate
        self._ctx.gate.require(self._ctx.gate.check_invoke(PROVIDER, capability, channel=CHANNEL, conditions=self._ctx.conditions(),
                                                            point=f"deal-to-cash:read:{capability}"))
        self._calls += 1
        res = self._a.execute(capability, dict(request), None)
        if not getattr(res, "ok", False):
            data = getattr(res, "data", {}) or {}
            raise SourceError(f"{capability}: {getattr(res, 'error', 'failed')}", retryable=bool(getattr(res, "retryable", False)),
                              missing_scopes=tuple(data.get("missing_scopes", ())), authorization_denied=str(data.get("authorization_denied", "")))
        if self._access is not None:
            self._access.verify_result(res)             # the call was made as the person and in the mode that were authorized, or it is refused
        return res

    def _tag_hops(self) -> Tuple[str, ...]:
        a = self._access
        return () if a is None else (f"principal:{a.principal.id}", f"authmode:{a.connection.authorization_mode}")

    def fetch(self, *, close_date_from: str, close_date_to: str, pipeline: str = "") -> EvidenceBundle:
        cache_key = f"deal-to-cash:{close_date_from}:{close_date_to}:{pipeline}"
        reader = None
        if self._access is not None:
            self._access.require()                      # a connection being disconnected serves nothing, not even from the cache
            if self._cache and self._access.store is not None:
                reader = PrincipalTag.of(self._access.connection, self._access.principal)
                hit = self._access.store.get(KIND_EVIDENCE, cache_key, reader)
                if hit is not None:
                    return EvidenceBundle(hit.objects, hit.tags, hit.notes + ("served from this principal's own cache: no HubSpot call was made",), 0, dict(hit.identity))
        bundle = self._fetch(close_date_from=close_date_from, close_date_to=close_date_to, pipeline=pipeline)
        if reader is not None:
            self._access.store.put(KIND_EVIDENCE, cache_key, bundle, reader, label=bundle.tags[0] if bundle.tags else None, conditions=self._ctx.conditions())
        return bundle

    def _fetch(self, *, close_date_from: str, close_date_to: str, pipeline: str = "") -> EvidenceBundle:
        notes: List[str] = []
        tags: List[Tagged] = []
        objects: List[BusinessObject] = []
        gate = self._ctx.gate

        pipes = self._run("crm.pipeline.read", {}).data.get("pipelines", [])
        won_stages = tuple(s["id"] for p in pipes for s in p.get("stages", []) if s.get("is_won"))
        found = self._run("crm.deal.search", {"closed_won": True, "close_date_from": close_date_from, "close_date_to": close_date_to,
                                              **({"pipeline": pipeline} if pipeline else {})})
        deals = list(found.data.get("deals", []))
        if found.data.get("truncated"):
            notes.append("the deal search was cut off (page budget or the 10,000-result cap): narrow the date window")
        if len(deals) > self._max:
            notes.append(f"{len(deals)} deals found; only the first {self._max} were read")
            deals = deals[: self._max]

        deal_payloads: List[Mapping[str, Any]] = []
        for d in deals:
            r = self._run("crm.deal.read", {"deal_id": d["id"]})
            if r.data.get("associations_truncated"):
                notes.append(f"deal {d['id']}: more associations exist than were read")
            deal_payloads.append(r.data)

        contact_ids = sorted({c for p in deal_payloads for c in p["associations"].get("contacts", [])})
        company_ids = sorted({c for p in deal_payloads for c in p["associations"].get("companies", [])})
        contacts: Dict[str, Contact] = {}
        if contact_ids:
            try:
                rows = self._run("crm.contact.read", {"contact_ids": contact_ids}).data["results"]
            except SourceError as e:
                if not e.authorization_denied:
                    raise
                rows = []                               # this person may not read those contacts: omitted and said so, never read with another credential
                notes.append(f"contacts were not read: HubSpot refused this user ({e.authorization_denied}); the findings below do not use them")
            for row in rows:
                o = normalize(PROVIDER, row, object_type="contact", provider_ref=row["id"])
                if o is not None:
                    contacts[row["id"]] = o
                    objects.append(o)
        companies: Dict[str, str] = {}
        if company_ids:
            try:
                crows = self._run("crm.company.read", {"company_ids": company_ids}).data["results"]
            except SourceError as e:
                if not e.authorization_denied:
                    raise
                crows = []
                notes.append(f"companies were not read: HubSpot refused this user ({e.authorization_denied}); the findings below do not use them")
            for row in crows:
                companies[row["id"]] = str((row.get("properties") or {}).get("name", ""))

        deal_objs: List[Deal] = []
        for p in deal_payloads:
            payload = dict(p, default_currency=self._default_currency, won_stage_ids=won_stages)
            deal = normalize(PROVIDER, payload, object_type="deal", provider_ref=p["id"])
            if deal is None:
                continue
            if not deal.currency:
                notes.append(f"deal {deal.prov.provider_ref} has no currency (no deal_currency_code and no default_currency): its amounts are not compared")
            deal_objs.append(deal)
            objects.append(deal)

        # HubSpot's own invoices and their commerce payments (a deal billed outside HubSpot has none)
        inv_to_deal: Dict[str, str] = {}
        for p in deal_payloads:
            for iid in p["associations"].get("invoices", []):
                inv_to_deal[iid] = p["id"]
        if inv_to_deal:
            try:
                r = self._run("commerce.invoice.read", {"invoice_ids": sorted(inv_to_deal)})
            except CapabilityNotUsable as e:
                notes.append(f"HubSpot invoices were not read: {e}")
            else:
                if r.data.get("payments_unavailable"):
                    notes.append(f"HubSpot payments were not read: {r.data['payments_unavailable']}")
                by_deal = {d.prov.provider_ref: d for d in deal_objs}
                for row in r.data.get("invoices", []):
                    deal = by_deal.get(inv_to_deal.get(row["id"], ""))
                    who = ""
                    if deal and deal.contact_refs and deal.contact_refs[0] in contacts:
                        who = contacts[deal.contact_refs[0]].email
                    inv = normalize(PROVIDER, {**row, "deal_refs": [inv_to_deal[row["id"]]], "customer_ref": who}, object_type="invoice",
                                    provider_ref=row["id"])
                    if inv is not None:
                        objects.append(inv)
                cur_by_invoice = {o.prov.provider_ref: o.currency for o in objects if isinstance(o, InvoiceRecord) and o.prov.provider == PROVIDER}
                inv_of_pay = {pid: iid for iid, pids in r.data.get("payment_links", {}).items() for pid in pids}
                for row in r.data.get("payments", []):
                    iid = inv_of_pay.get(row["id"], "")
                    pay = normalize(PROVIDER, {**row, "invoice_ref": iid, "currency": cur_by_invoice.get(iid, "")}, object_type="commerce_payment",
                                    provider_ref=row["id"])
                    if pay is not None:
                        objects.append(pay)

        # one label for the whole read: derived data inherits it (and HubSpot's restrictions) wherever it goes next
        tags.append(gate.tag(PROVIDER, "crm.deal.read", tuple(o.digest() for o in objects), channel=CHANNEL, via=self._tag_hops()))
        ident = self._access.identity_record() if self._access is not None else {}
        return EvidenceBundle(tuple(objects), tuple(tags), tuple(notes), self._calls, ident)

    def preflight(self) -> Tuple[str, ...]:
        """The write-back properties that do NOT exist on the deal object (empty when all do). Needs ``crm.schemas.deals.read``."""
        missing = []
        for name in WRITEBACK_PROPERTIES:
            if not self._run("crm.property.read", {"name": name}).data.get("exists"):
                missing.append(name)
        return tuple(missing)


class SourceError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False, missing_scopes: Tuple[str, ...] = (), authorization_denied: str = "") -> None:
        super().__init__(message)
        self.retryable, self.missing_scopes = retryable, missing_scopes
        #: "unauthorized" | "insufficient_scope" | "forbidden" | "authorization_unavailable": HubSpot (or the authorization) refused THIS credential. Final for it.
        self.authorization_denied = authorization_denied


class CapabilityNotUsable(RuntimeError):
    pass


# ── execution ───────────────────────────────────────────────────────────────────────────────────────────
EXECUTED_VERIFIED = "EXECUTED_VERIFIED"          # written AND read back as intended
EXECUTED_HELD = "EXECUTED_HELD"                  # the provider accepted it but the read-back could not confirm it
REFUTED = "REFUTED"                              # the read-back shows something else
FAILED = "FAILED"
DUPLICATE_SUPPRESSED = "DUPLICATE_SUPPRESSED"    # this key was already executed: nothing was sent
REFUSED_NO_APPROVAL = "REFUSED_NO_APPROVAL"
REFUSED_CAPABILITY = "REFUSED_CAPABILITY"
REFUSED_DATA_USE = "REFUSED_DATA_USE"
RECOVERED_VERIFIED = "RECOVERED_VERIFIED"        # an earlier attempt's write was not confirmed; a read-back found it, as intended. Nothing was sent now
OUTCOME_UNCERTAIN = "OUTCOME_UNCERTAIN"          # the write was sent and no usable answer came back; it may exist. Not repeated; see the journal
REFUSED_UNRESOLVED = "REFUSED_UNRESOLVED"        # an earlier attempt is open (uncertain, held or refuted): refused until a read-back or a person settles it
REFUSED_AUTHORIZATION = "REFUSED_AUTHORIZATION"  # the connection's authorization mode / workload / principal does not permit this use (see ``error``)
REFUSED_PRINCIPAL = "REFUSED_PRINCIPAL"          # the journal holds this key for another principal: nothing is said about it and nothing is sent


@dataclass(frozen=True)
class WritebackOutcome:
    proposal_id: str
    capability: str
    status: str
    provider_object_id: str = ""
    verification: VerificationState = VerificationState.NOT_APPLICABLE
    mismatches: Tuple[str, ...] = ()
    error: str = ""
    retryable: bool = False
    data_use_codes: Tuple[str, ...] = ()
    receipt: Optional[object] = None             # projects.contracts.ActionReceipt
    identity: Mapping[str, str] = field(default_factory=dict)   # who the call was made as (the person, the agent, the mode, the connection): ids only

    @property
    def done(self) -> bool:
        return self.status in (EXECUTED_VERIFIED, DUPLICATE_SUPPRESSED, RECOVERED_VERIFIED) and self.verification.is_success

    def minimised(self) -> dict:
        """What may be kept: ids, a digest-free verdict, no field values."""
        out = {"proposal_id": self.proposal_id, "capability": self.capability, "status": self.status,
               "provider_object_id": self.provider_object_id, "verification": self.verification.value,
               "mismatch_fields": [m.split(":", 1)[0] for m in self.mismatches], "data_use": list(self.data_use_codes)}
        if self.identity:
            out["identity"] = dict(self.identity)
        return out


class DealToCashExecutor:
    def __init__(self, registry: Any, ctx: DataUseContext, evidence_tags: Sequence[Tagged], *,
                 store: Optional[IdempotencyStore] = None, allow_unverified: Iterable[str] = (), intent_hash: str = "",
                 journal: Optional[DealToCashJournal] = None, quiet_period_s: float = 30.0, clock=None) -> None:
        """``journal``: the durable execution state (``DealToCashJournal.at(path)``); without one a process-local journal is used, which
        still refuses to repeat an UNCERTAIN write but forgets everything at exit. ``store`` is the older ``key -> reference`` map, still
        honoured (and still written on a verified write). ``quiet_period_s``: how long after ``sent`` a completed lookup that finds nothing
        is NOT yet taken as proof that the write did not happen (a request that timed out client-side may still be applied)."""
        self._reg, self._ctx = registry, ctx
        self._access = getattr(ctx, "authorization", None)       # a HubSpotAccess: when present, the write is authorized, made and attributed as that principal
        self._tags = tuple(evidence_tags)
        self._store = store if store is not None else InMemoryIdempotencyStore()
        self._allow = frozenset(allow_unverified)
        self._intent = intent_hash
        self._journal = journal if journal is not None else DealToCashJournal.memory()
        self._quiet = float(quiet_period_s)
        import time as _time  # noqa: PLC0415
        self._now = clock or _time.time

    @property
    def journal(self) -> DealToCashJournal:
        return self._journal

    def execute(self, proposal: WritebackProposal, approval: Optional[Approval]) -> WritebackOutcome:
        pid, cap = proposal.proposal_id, proposal.capability

        # 1. an approval of THIS content, by a named person
        if (approval is None or not approval.approver or approval.proposal_id != pid
                or approval.content_digest != proposal.content_digest()):
            return WritebackOutcome(pid, cap, REFUSED_NO_APPROVAL, error="no approval for this exact content (an edited proposal needs a new approval)")

        # 1b. the authorization: this connection, this workload, this person (and the agent acting for them). A refusal says why and sends nothing.
        ident: Dict[str, str] = {}
        if self._access is not None:
            decision = self._access.authorize()
            if not decision.allowed:
                return WritebackOutcome(pid, cap, REFUSED_AUTHORIZATION, error=f"[{decision.code}] {decision.reason}",
                                        identity=self._access.identity_record())
            ident = self._access.identity_record()

        # 2. the capability may be used (VERIFIED by default; AVAILABLE_UNVERIFIED only when opted in; never UNKNOWN/UNSUPPORTED/POLICY_BLOCKED)
        status = connector_capability(proposal.provider, cap)
        if not status.permitted(opted_in=cap in self._allow):
            return WritebackOutcome(pid, cap, REFUSED_CAPABILITY, error=f"{proposal.provider}.{cap}: {status.why_not_permitted()}", identity=ident)
        adapter = self._access.adapter if self._access is not None else self._reg.get(proposal.provider)
        if adapter is None:
            return WritebackOutcome(pid, cap, FAILED, error="no adapter registered for the provider", identity=ident)

        # 3. provider data-use: the call, then the write into the customer's own system (labels travel; learning is not on this path)
        gate = self._ctx.gate
        cond = self._ctx.conditions(human_approved=True)
        codes: List[str] = []
        d1 = gate.check_invoke(proposal.provider, cap, channel=CHANNEL, conditions=cond, point="deal-to-cash:write")
        codes.append(d1.code)
        subject = gate.derive(dict(proposal.request), *self._tags, transform="deal-to-cash-writeback") if self._tags else dict(proposal.request)
        d2 = gate.check_export(subject, destination_kind="customer_system", destination_id=proposal.provider, conditions=cond,
                               point="deal-to-cash:writeback")
        codes.append(d2.code)
        if not (d1.allowed and d2.allowed):
            denied = d1 if not d1.allowed else d2
            return WritebackOutcome(pid, cap, REFUSED_DATA_USE, error=denied.reason, data_use_codes=tuple(codes), identity=ident)

        key = proposal.idempotency_key
        codes_t = tuple(codes)

        def outcome(status: str, ref: str = "", *, verification: VerificationState = VerificationState.NOT_APPLICABLE, problems: Sequence[str] = (),
                    error: str = "", retryable: bool = False, receipt: Optional[object] = None) -> WritebackOutcome:
            out = WritebackOutcome(pid, cap, status, provider_object_id=ref, verification=verification, mismatches=tuple(problems), error=error,
                                   retryable=retryable, data_use_codes=codes_t, receipt=receipt, identity=ident)
            self._keep_receipt(out)
            return out

        # 4. idempotency: one execution per key, from the durable journal (and the older key -> reference store)
        try:
            rec = self._journal.get(key)
        except Exception:  # noqa: BLE001 - an unreadable journal must never become "nothing was sent"
            return outcome(FAILED, error="the execution journal could not be read: nothing was sent")
        if self._access is not None:
            holder = rec.principal if rec is not None else ""
            if (rec is not None and holder != self._access.principal.id) or (rec is None and self._store.get(key)):
                # a record of this key made for someone else (or one whose owner cannot be established) is not served to this principal: replaying it would
                # tell them that an object exists which they may not be able to see, and would act on another person's authority
                return outcome(REFUSED_PRINCIPAL, error="this write is held under another principal (or one that cannot be established): nothing was sent")
        if rec is not None and rec.content_digest and rec.content_digest != proposal.content_digest():
            return outcome(REFUSED_UNRESOLVED, error="the journal holds this key for different content: nothing was sent")
        prior = (rec.provider_ref if rec is not None and rec.state == J_VERIFIED else "") or self._store.get(key) or ""
        if prior:                                             # (a) a write already confirmed: replay it, after a fresh read-back
            obs = adapter.observe(prior)
            problems = _verify(proposal, obs) if getattr(obs, "found", False) else ("not found on read-back",)
            v = VerificationState.VERIFIED if (getattr(obs, "found", False) and not problems) else VerificationState.REFUTED
            return outcome(DUPLICATE_SUPPRESSED, prior, verification=v, problems=problems)
        if rec is not None and rec.is_open:                   # (b) sent earlier, never confirmed: do not repeat it; look it up
            settled = self._settle_open(proposal, approval, adapter, rec, outcome)
            if settled is not None:
                return settled
            rec = self._journal.get(key)                      # established as not done (completed lookup, quiet period over): fall through

        # 5. claim the key, record `sent` BEFORE the request leaves, then write under an envelope bound to this exact content
        try:
            attempt = self._journal.claim(key, proposal_id=pid, capability=cap, provider=proposal.provider, kind=proposal.kind,
                                          deal_ref=proposal.deal_ref, content_digest=proposal.content_digest(), approver=approval.approver,
                                          decision_id=approval.decision_id, principal=ident.get("principal", ""), mode=ident.get("mode", ""),
                                          agent=ident.get("agent", ""))
            if attempt is None:
                return outcome(REFUSED_UNRESOLVED, error="another attempt holds this key (in flight or unresolved): nothing was sent")
            self._journal.sent(key, attempt)
        except JournalError as e:
            return outcome(FAILED, error=f"{e}: nothing was sent")
        envelope = GovernedEnvelope(self._intent or proposal.content_digest(), cap, proposal.provider, proposal.tier)
        try:
            res = adapter.execute(cap, proposal.as_request(), envelope)
        except Exception as e:  # noqa: BLE001 - the request may or may not have left: uncertain, never "failed"
            return self._uncertain(proposal, approval, adapter, key, attempt, f"adapter raised {e.__class__.__name__}", outcome)
        if not getattr(res, "ok", False):
            err = str(getattr(res, "error", "failed"))
            if (getattr(res, "data", {}) or {}).get("outcome_unknown"):
                return self._uncertain(proposal, approval, adapter, key, attempt, err, outcome)
            self._journal.outcome(key, attempt, "failed", reason=err)
            rec_, _ = to_action_receipt(capability=cap, provider=proposal.provider, ok=False, decision_id=approval.decision_id, error=err)
            return outcome(FAILED, error=err, retryable=bool(getattr(res, "retryable", False)), receipt=rec_)
        if self._access is not None:
            try:
                self._access.verify_result(res)
            except HubSpotAuthorizationDenied as e:       # the write was made as someone other than the person authorized: it MAY exist; never repeated
                return self._uncertain(proposal, approval, adapter, key, attempt, f"identity check failed: {e.decision.reason}", outcome)
        ref = str(getattr(res, "provider_object_id", ""))
        self._journal.outcome(key, attempt, "returned", provider_ref=ref)

        # 6. independent read-back: a separate GET of the object, compared with the intent (not with the write's reply)
        try:
            obs = adapter.observe(ref) if ref else None
        except Exception:  # noqa: BLE001 - an adapter that cannot observe leaves the write UNKNOWN (HELD), never SUCCEEDED
            obs = None
        if obs is None:
            reconciled, problems = None, ()
        elif not getattr(obs, "found", False):
            reconciled, problems = False, ("object not found on read-back",)
        else:
            problems = _verify(proposal, obs)
            reconciled = not problems
        receipt, verification = to_action_receipt(capability=cap, provider=proposal.provider, ok=True, provider_object_id=ref,
                                                  reconciled=reconciled, decision_id=approval.decision_id)
        self._journal.readback(key, attempt, status=("verified" if reconciled else "refuted" if reconciled is False else "held"),
                               provider_ref=ref, detail="; ".join(problems))
        if reconciled:
            self._store.put(key, ref)
            st = EXECUTED_VERIFIED
        else:
            st = REFUTED if reconciled is False else EXECUTED_HELD
        return outcome(st, ref, verification=verification, problems=problems, receipt=receipt)

    def _keep_receipt(self, out: WritebackOutcome) -> None:
        """Hold the minimal receipt (ids, digests, verdict, identity) in the access's principal-scoped store: it tells a reader that an object exists, so
        it is served only to the principal it was made for (or one with provable equal-or-greater access)."""
        a = self._access
        if a is None or a.store is None or not out.identity:
            return
        a.store.put(KIND_RECEIPT, out.proposal_id, minimal_receipt(out, out.identity), PrincipalTag.of(a.connection, a.principal))

    # ── recovery ────────────────────────────────────────────────────────────────────────────────────────
    def _uncertain(self, proposal: WritebackProposal, approval: Approval, adapter: Any, key: str, attempt: str, why: str, outcome) -> WritebackOutcome:
        """The write left and no usable answer came back. Record it as UNCERTAIN and look it up now; never report it as a plain failure."""
        self._journal.outcome(key, attempt, "uncertain", reason=why)
        settled = self._settle_open(proposal, approval, adapter, self._journal.get(key), outcome, fresh=True)
        if settled is not None and settled.status in (RECOVERED_VERIFIED, REFUTED):
            return settled                                     # the write was found (as intended, or not): that is the answer
        return outcome(OUTCOME_UNCERTAIN, error=f"the write was sent and no confirmed answer came back ({why}); it may exist and is NOT repeated: "
                                                "read it back later (re-run) or resolve it with evidence", retryable=False)

    def _lookup(self, proposal: WritebackProposal, adapter: Any) -> Tuple[str, str, Tuple[str, ...], bool]:
        """(state, ref, problems, authoritative): state is 'present' (the write exists, ``problems`` empty when it is as intended), 'absent' or
        'unknown'. A property update is looked up by reading the deal: the intended values present -> done; the proposal's own ``expected``
        (pre-write) values still there -> absent; anything else is ambiguous (someone else changed it) -> unknown."""
        req = proposal.as_request()
        if proposal.kind == KIND_DEAL_UPDATE:
            ref = f"deals/{proposal.request['deal_id']}"
            obs = adapter.observe(ref)
            if not getattr(obs, "found", False):
                return "unknown", "", (), False
            if not _verify(proposal, obs):
                return "present", ref, (), True
            props = (getattr(obs, "data", {}) or {}).get("properties", {}) or {}
            expected = dict(proposal.request.get("expected") or {})
            if expected and all(str(props.get(k) if props.get(k) is not None else "") == str(v) for k, v in expected.items()):
                return "absent", "", (), True
            return "unknown", ref, (), False
        locate = getattr(adapter, "locate", None)
        if not callable(locate):
            return "unknown", "", (), False
        obs = locate(proposal.capability, req)
        data = getattr(obs, "data", {}) or {}
        if getattr(obs, "found", False):
            return "present", str(getattr(obs, "resource_ref", "")), _verify(proposal, obs), True
        return ("absent" if data.get("authoritative") else "unknown"), "", (), bool(data.get("authoritative"))

    def _settle_open(self, proposal: WritebackProposal, approval: Approval, adapter: Any, rec: Any, outcome, *, fresh: bool = False) -> Optional[WritebackOutcome]:
        """Settle an open earlier attempt by READ-BACK. Returns the outcome to give the caller, or ``None`` when the earlier attempt is
        established as NOT done and a new attempt may follow."""
        key, cap = proposal.idempotency_key, proposal.capability
        try:
            if rec.provider_ref:                               # the write answered with a reference; only the read-back is missing or failed
                obs = adapter.observe(rec.provider_ref)
                if getattr(obs, "found", False):
                    state, ref, problems, auth = "present", rec.provider_ref, _verify(proposal, obs), True
                else:
                    state, ref, problems, auth = "unknown", rec.provider_ref, (), False
            else:
                state, ref, problems, auth = self._lookup(proposal, adapter)
        except Exception as e:  # noqa: BLE001
            return outcome(REFUSED_UNRESOLVED, error=f"an earlier attempt is open and could not be looked up ({e.__class__.__name__}): not repeated")
        if state == "present":
            if problems:
                self._journal.readback(key, rec.attempt, status="refuted", provider_ref=ref, detail="; ".join(problems), recovery=True)
                return outcome(REFUTED, ref, verification=VerificationState.REFUTED, problems=problems,
                               error="an earlier attempt's write exists but is not as intended: not repeated")
            self._journal.readback(key, rec.attempt, status="verified", provider_ref=ref, recovery=True)
            self._store.put(key, ref)
            receipt, v = to_action_receipt(capability=cap, provider=proposal.provider, ok=True, provider_object_id=ref, reconciled=True,
                                           decision_id=approval.decision_id)
            return outcome(RECOVERED_VERIFIED, ref, verification=v, receipt=receipt)
        if state == "absent" and auth:
            age = self._now() - (rec.sent_at or rec.planned_at)
            if rec.sent_at and age < self._quiet:
                return outcome(REFUSED_UNRESOLVED, error=f"an earlier attempt was sent {int(age)}s ago and a completed lookup finds nothing, but a request "
                                                         f"that timed out may still be applied: not repeated before {int(self._quiet)}s have passed")
            self._journal.readback(key, rec.attempt, status="absent", authoritative=True, detail="completed lookup found nothing", recovery=True)
            return None
        return outcome(REFUSED_UNRESOLVED, error="an earlier attempt of this write is open and a read-back could not settle it: not repeated; "
                                                 "a person can resolve it with evidence (journal.resolve)")


def _verify(p: WritebackProposal, obs: Any) -> Tuple[str, ...]:
    """Compare what the provider STORED (the observation) with what the proposal intended. Returns the mismatches; empty = as intended."""
    data = getattr(obs, "data", {}) or {}
    props = data.get("properties", {}) or {}
    assoc = data.get("associations", {}) or {}
    req = p.request
    bad: List[str] = []
    if p.kind == KIND_DEAL_UPDATE:
        for k, v in dict(req["properties"]).items():
            if str(props.get(k, "") if props.get(k) is not None else "") != str(v):
                bad.append(f"{k}: stored value differs from the proposal")
    elif p.kind == KIND_TASK:
        if str(props.get("hs_task_subject", "")) != str(req["subject"])[:255]:
            bad.append("hs_task_subject: stored value differs from the proposal")
        if f"[rdo:{p.idempotency_key}]" not in str(props.get("hs_task_body", "")):
            bad.append("hs_task_body: idempotency marker missing")
        if str(req["deal_id"]) not in assoc.get("deals", []):
            bad.append("associations.deals: the task is not on the deal")
    elif p.kind == KIND_NOTE:
        if f"[rdo:{p.idempotency_key}]" not in str(props.get("hs_note_body", "")):
            bad.append("hs_note_body: idempotency marker missing")
        if str(req["deal_id"]) not in assoc.get("deals", []):
            bad.append("associations.deals: the note is not on the deal")
    elif p.kind == KIND_INVOICE_DRAFT:
        if str(props.get("hs_invoice_status", "")).lower() != "draft":
            bad.append("hs_invoice_status: the invoice is not a draft")
        if str(props.get("hs_currency", "")).upper() != str(req["currency"]).upper():
            bad.append("hs_currency: stored value differs from the proposal")
        if str(req["deal_id"]) not in assoc.get("deals", []):
            bad.append("associations.deals: the invoice is not on the deal")
    return tuple(bad)


# ── the Mission, end to end ─────────────────────────────────────────────────────────────────────────────
@dataclass
class DealToCashReport:
    bundle: EvidenceBundle
    findings: Tuple[DealFinding, ...]
    proposals: Tuple[WritebackProposal, ...]
    followups: Tuple[Any, ...] = ()              # FollowupProposal drafts (e-mail), never sent here
    notes: Tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"findings": [f.explain() for f in self.findings], "proposals": [p.describe() for p in self.proposals],
                "followup_drafts": [{"to": f.to_ref, "subject": f.subject, "content_digest": f.content_digest()} for f in self.followups],
                "notes": list(self.notes)}


def investigate(source: HubSpotDealSource, *, close_date_from: str, close_date_to: str, today: str,
                config: ProposalConfig = ProposalConfig(), extra: Optional[EvidenceBundle] = None, grace_days: int = 7,
                tolerance_cents: int = 0, check_properties: bool = True) -> DealToCashReport:
    """Read -> reconcile -> propose. ``extra`` is the billing provider's invoices/payments as an :class:`EvidenceBundle` (so the same call
    runs over Stripe, QuickBooks, Xero or HubSpot's own invoices). Nothing is written."""
    bundle = source.fetch(close_date_from=close_date_from, close_date_to=close_date_to)
    if extra is not None:
        bundle = bundle.extend(extra)
    notes = list(bundle.notes)
    findings = reconcile_deals(bundle.objects, today=today, grace_days=grace_days, tolerance_cents=tolerance_cents)
    proposals = propose_writebacks(findings, config=config)
    if check_properties and proposals:
        try:
            missing = source.preflight()
        except SourceError as e:
            missing = ()
            notes.append(f"could not check the write-back properties ({e}); a deal update fails if they do not exist")
        if missing:
            notes.append("write-back properties missing on the deal object: " + ", ".join(missing) + " (create them, then re-run); "
                         "deal updates are not proposed")
            proposals = tuple(p for p in proposals if p.kind != KIND_DEAL_UPDATE)
    _, drafts = followups_for_overdue(findings, bundle.objects, today=today)
    return DealToCashReport(bundle, findings, proposals, drafts, tuple(notes))
