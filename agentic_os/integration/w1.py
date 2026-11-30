"""Workflow W1: lead capture -> CRM -> qualification -> follow-up -> conversion, on the outbound boundary.

A signed lead arrives at the webhook route (``webhook_route``) and is stored by the durable inbox; ``LeadWorker`` consumes it:

    event -> parsed (a form post or a Meta ``leadgen`` envelope) -> identity resolved (never merged unless RESOLVED, AMBIGUOUS parked)
          -> CRM person and opportunity (``crm.person.upsert``, ``crm.opportunity.create``)
          -> qualification with the person's own ``qualify.criteria`` (every criterion cited; an unknown field is never "met")
          -> a follow-up PROPOSAL shaped by their context (``propose_outreach``): nothing is proposed for a suppressed or unconsented contact
          -> the follow-up goes out as ``comms.send``: a person approves exactly that message, or a standing grant covers it
          -> a conversion event (reply, appointment, payment) moves the opportunity (``crm.opportunity.update_stage``) and returns a receipt.

Every effect on a provider is a gateway call (``GatewayCaller``): the worker, the scheduler (``FollowupQueue``), Sidekick (``SidekickFollowup``)
and a mission node (``mission_operator``) hold no provider client and no boundary reference, only the gateway. They differ in the
``protocol`` label they put on the request, which the boundary's audit records and its decision ignores.

**The definition names capabilities; the route supplies the connection.** ``DEFINITION`` lists steps by capability and a *role* (``crm``,
``messaging.email``); ``Routes`` maps a role to a connection (binding). Switching a role to another connection (direct, self-hosted or
managed, in any order) changes no definition and no business record, and authorizes nothing: grants, approvals and consent were given for
the old connection and are refused on the new one until given again (``standing_binding_changed``, ``approval_binding_changed``,
``consent_binding_changed`` unless a person records a ``carry_over``). Nothing here knows of any commercial connectivity service.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ._sqlite import SqliteFile
from .durable_inbox import ClaimedEvent, DurableEventInbox
from .outbound import effect_id_for

DEFINITION: Dict[str, Any] = {
    "id": "w1.lead-to-conversion", "version": 1,
    "title": "Lead capture, CRM, qualification, follow-up, conversion",
    "steps": [
        {"step": "crm_person", "capability": "crm.person.upsert", "role": "crm"},
        {"step": "crm_opportunity", "capability": "crm.opportunity.create", "role": "crm"},
        {"step": "followup", "capability": "comms.send", "role": "messaging.email"},
        {"step": "convert", "capability": "crm.opportunity.update_stage", "role": "crm"},
    ],
    "context": {"qualify": "acquisition.lead_qualification", "comms": "operations.customer_comms"},
}

#: a conversion event type -> the stage the opportunity moves to
CONVERSION_STAGES = {"lead.replied": "ENGAGED", "appointment.booked": "MEETING", "payment.succeeded": "WON"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS leads(
  lead_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, source TEXT NOT NULL, external_id TEXT NOT NULL, received_at REAL NOT NULL,
  name TEXT NOT NULL, email TEXT NOT NULL, phone TEXT NOT NULL, fields TEXT NOT NULL, utm TEXT NOT NULL, consent TEXT NOT NULL,
  state TEXT NOT NULL, entity_id TEXT NOT NULL DEFAULT '', person_ref TEXT NOT NULL DEFAULT '', opp_ref TEXT NOT NULL DEFAULT '',
  qualification TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '', UNIQUE(tenant, source, external_id));
CREATE INDEX IF NOT EXISTS leads_email ON leads(tenant, email);
CREATE TABLE IF NOT EXISTS followups(
  id TEXT PRIMARY KEY, tenant TEXT NOT NULL, lead_id TEXT NOT NULL, effect_id TEXT NOT NULL, args TEXT NOT NULL, proposal TEXT NOT NULL,
  not_before REAL NOT NULL, state TEXT NOT NULL, code TEXT NOT NULL DEFAULT '', receipt TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS timeline(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, lead_id TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS routes(
  tenant TEXT NOT NULL, role TEXT NOT NULL, binding_id TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(tenant, role));
CREATE TABLE IF NOT EXISTS route_log(seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, role TEXT NOT NULL, binding_id TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL);
"""


def lead_id_for(tenant: str, source: str, external_id: str) -> str:
    return hashlib.sha256(json.dumps([tenant, source, external_id]).encode()).hexdigest()[:20]


class W1Store:
    """The workflow's own ledger: leads, follow-ups, the timeline a screen shows, and the role -> connection routes."""

    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _SCHEMA, what="W1 ledger")

    def close(self) -> None:
        self._db.close()

    # routes ───────────────────────────────────────────────────────────────────────────────────────────
    def set_route(self, tenant: str, role: str, binding_id: str, *, actor: str) -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO routes(tenant,role,binding_id,actor,at) VALUES(?,?,?,?,?)", (tenant, role, binding_id, actor, self.clock()))
            c.execute("INSERT INTO route_log(tenant,role,binding_id,actor,at) VALUES(?,?,?,?,?)", (tenant, role, binding_id, actor, self.clock()))

    def route(self, tenant: str, role: str) -> str:
        with self._db.tx() as c:
            r = c.execute("SELECT binding_id FROM routes WHERE tenant=? AND role=?", (tenant, role)).fetchone()
        return r["binding_id"] if r else ""

    def route_rows(self, tenant: str, role: str) -> List[dict]:
        with self._db.tx() as c:
            return [{"binding_id": r["binding_id"], "actor": r["actor"], "at": r["at"]} for r in c.execute("SELECT binding_id, actor, at FROM route_log WHERE tenant=? AND role=? ORDER BY seq", (tenant, role))]

    def route_history(self, tenant: str, role: str) -> List[str]:
        with self._db.tx() as c:
            return [r["binding_id"] for r in c.execute("SELECT binding_id FROM route_log WHERE tenant=? AND role=? ORDER BY seq", (tenant, role))]

    # leads ────────────────────────────────────────────────────────────────────────────────────────────
    def add_lead(self, lead_id: str, tenant: str, sub: "LeadSubmission") -> bool:
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO leads(lead_id,tenant,source,external_id,received_at,name,email,phone,fields,utm,consent,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (lead_id, tenant, sub.source, sub.external_id, self.clock(), sub.name, sub.email, sub.phone, json.dumps(sub.fields, sort_keys=True),
                             json.dumps(sub.utm, sort_keys=True), json.dumps(sub.consent, sort_keys=True), "received"))
            return cur.rowcount == 1

    def lead(self, lead_id: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM leads WHERE lead_id=?", (lead_id,)).fetchone()
        return self._lead(r) if r else None

    @staticmethod
    def _lead(r) -> dict:
        d = dict(r)
        for k in ("fields", "utm", "consent"):
            d[k] = json.loads(d[k] or "{}")
        d["qualification"] = json.loads(d["qualification"]) if d["qualification"] else None
        return d

    def leads(self, tenant: str) -> List[dict]:
        with self._db.tx() as c:
            return [self._lead(r) for r in c.execute("SELECT * FROM leads WHERE tenant=? ORDER BY received_at, lead_id", (tenant,))]

    def lead_by_email(self, tenant: str, email: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM leads WHERE tenant=? AND lower(email)=lower(?) ORDER BY received_at LIMIT 1", (tenant, email)).fetchone()
        return self._lead(r) if r else None

    def update_lead(self, lead_id: str, **kw: Any) -> None:
        cols = {k: (json.dumps(v, sort_keys=True) if k == "qualification" and v is not None else v) for k, v in kw.items()}
        with self._db.tx() as c:
            c.execute(f"UPDATE leads SET {', '.join(k + '=?' for k in cols)} WHERE lead_id=?", (*cols.values(), lead_id))

    # follow-ups ───────────────────────────────────────────────────────────────────────────────────────
    def add_followup(self, fid: str, tenant: str, lead_id: str, args: Mapping[str, Any], proposal: Mapping[str, Any], not_before: float, state: str) -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR IGNORE INTO followups(id,tenant,lead_id,effect_id,args,proposal,not_before,state,created) VALUES(?,?,?,?,?,?,?,?,?)",
                      (fid, tenant, lead_id, effect_id_for(tenant, str(args["binding_id"]), str(args["idempotency_key"])), json.dumps(dict(args), sort_keys=True),
                       json.dumps(dict(proposal), sort_keys=True, default=str), not_before, state, self.clock()))

    def followup(self, fid: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
        return self._fu(r) if r else None

    def followup_by_effect(self, effect_id: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM followups WHERE effect_id=?", (effect_id,)).fetchone()
        return self._fu(r) if r else None

    @staticmethod
    def _fu(r) -> dict:
        d = dict(r)
        d["args"], d["proposal"] = json.loads(d["args"]), json.loads(d["proposal"])
        d["receipt"] = json.loads(d["receipt"]) if d["receipt"] else None
        return d

    def followups(self, tenant: str, *, state: str = "", lead_id: str = "") -> List[dict]:
        q, a = "SELECT * FROM followups WHERE tenant=?", [tenant]
        if state:
            q, a = q + " AND state=?", a + [state]
        if lead_id:
            q, a = q + " AND lead_id=?", a + [lead_id]
        with self._db.tx() as c:
            return [self._fu(r) for r in c.execute(q + " ORDER BY created, id", a)]

    def update_followup(self, fid: str, **kw: Any) -> None:
        cols = {k: (json.dumps(v, sort_keys=True, default=str) if k == "receipt" and v is not None else v) for k, v in kw.items()}
        with self._db.tx() as c:
            c.execute(f"UPDATE followups SET {', '.join(k + '=?' for k in cols)} WHERE id=?", (*cols.values(), fid))

    # timeline ─────────────────────────────────────────────────────────────────────────────────────────
    def note(self, tenant: str, lead_id: str, kind: str, **detail: Any) -> None:
        with self._db.tx() as c:
            c.execute("INSERT INTO timeline(tenant,lead_id,kind,detail,at) VALUES(?,?,?,?,?)", (tenant, lead_id, kind, json.dumps(detail, sort_keys=True, default=str), self.clock()))

    def timeline(self, tenant: str, lead_id: str = "") -> List[dict]:
        with self._db.tx() as c:
            q, a = ("SELECT * FROM timeline WHERE tenant=? AND lead_id=? ORDER BY seq", (tenant, lead_id)) if lead_id else ("SELECT * FROM timeline WHERE tenant=? ORDER BY seq", (tenant,))
            return [{"seq": r["seq"], "lead_id": r["lead_id"], "kind": r["kind"], "detail": json.loads(r["detail"]), "at": r["at"]} for r in c.execute(q, a)]


class LeadDirectory:
    """The standing authorizer's ``RecipientDirectory`` for ``inbound_leads``: someone who sent a verified enquiry and is not parked or opted out."""

    def __init__(self, store: W1Store) -> None:
        self.store = store

    def member(self, tenant: str, subject: str, selector: str) -> bool:
        if selector != "inbound_leads":
            return False
        lead = self.store.lead_by_email(tenant, subject)
        return bool(lead) and lead["state"] not in ("received", "identity_parked", "rejected")


# ═══ parsing ═════════════════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class LeadSubmission:
    source: str                        # form | meta_leadgen | csv
    external_id: str
    name: str
    email: str
    phone: str = ""
    fields: Mapping[str, Any] = field(default_factory=dict)
    utm: Mapping[str, str] = field(default_factory=dict)
    consent: Mapping[str, Any] = field(default_factory=dict)      # {"email": ["service", "sales_followup"]}: what the form asked and the person ticked


class BadLead(ValueError):
    """The event is not a usable lead. The inbox retries it and then moves it to the dead-letter queue."""


def parse_event(event: Any, *, fetch_lead: Optional[Callable[[str], Mapping[str, Any]]] = None) -> Tuple[str, Any]:
    """``(kind, payload)``: ``("lead", LeadSubmission)`` or ``("conversion", {...})``. Raises :class:`BadLead` for anything else."""
    try:
        d = json.loads(bytes(event.body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise BadLead("not json") from None
    if not isinstance(d, dict):
        raise BadLead("not an object")
    if event.provider == "meta":
        entries = [ch for e in d.get("entry", []) for ch in e.get("changes", []) if ch.get("field") == "leadgen"]
        if len(entries) != 1 or fetch_lead is None:
            raise BadLead("one leadgen change and a lead retriever are needed")
        lg = str(entries[0].get("value", {}).get("leadgen_id", ""))
        got = fetch_lead(lg)                                              # the Graph API read; a simulator here (see docs/integrations/W1.md)
        fields = {x["name"]: (x.get("values") or [""])[0] for x in got.get("field_data", [])}
        return "lead", _submission("meta_leadgen", lg, fields, got)
    typ = str(d.get("type", ""))
    if typ == "lead.created":
        return "lead", _submission("form", str(d.get("id") or event.event_id), dict(d.get("fields") or {}), d)
    if typ in CONVERSION_STAGES:
        email = str((d.get("contact") or {}).get("email") or d.get("email") or "").strip().lower()
        if not email:
            raise BadLead("a conversion event names the contact's email")
        return "conversion", {"type": typ, "email": email, "event_id": str(d.get("id") or event.event_id)}
    raise BadLead(f"unknown event type {typ!r}")


def _submission(source: str, external_id: str, fields: Dict[str, Any], d: Mapping[str, Any]) -> LeadSubmission:
    email = str(fields.pop("email", "") or "").strip().lower()
    if "@" not in email or len(email) > 254:
        raise BadLead("a lead needs a valid email")
    name = str(fields.pop("name", "") or fields.pop("full_name", "") or "").strip()
    return LeadSubmission(source, external_id, name, email, str(fields.pop("phone", "") or ""), fields,
                          {k: str(v)[:100] for k, v in (d.get("utm") or {}).items()}, dict(d.get("consent") or {}))


# ═══ the gateway as the only way out ═════════════════════════════════════════════════════════════════
class GatewayCaller:
    """Builds a gateway request for a capability and invokes it. Holds the gateway and nothing else: no boundary, no adapter, no store."""

    def __init__(self, gateway: Any, principal_for: Callable[[str, str], Any]) -> None:
        self.gateway, self.principal_for = gateway, principal_for

    def __call__(self, protocol: str, subject: str, tenant: str, capability: str, args: Mapping[str, Any]) -> Any:
        from agentic_os.agent_gateway.contracts import GatewayRequest   # noqa: PLC0415
        return self.gateway.invoke(GatewayRequest(self.principal_for(subject, tenant), capability, dict(args), idempotency_key=str(args.get("idempotency_key") or ""), protocol=protocol))


@dataclass
class W1Config:
    tenant: str
    #: the standing policy a routine follow-up may run under ("" = every follow-up waits for a person)
    standing_policy_id: str = ""
    #: a terms grant for CRM writes ("" = each CRM write waits for a person)
    crm_grant_id: str = ""
    #: where a lead's consent is recorded and which connection captured it, by channel
    consent_binding: Mapping[str, str] = field(default_factory=lambda: {"email": "b-mail"})
    worker_subject: str = "worker:w1"
    default_purposes: Tuple[str, ...] = ()
    weekly_sent: Callable[[str], Optional[float]] = lambda email: 0.0


def context_resolver(store: Any) -> Callable[..., Any]:
    """``context(capability_id)`` -> the resolution of the person's entries for that capability (``agentic_os.user_context``; absent on a line that lacks it)."""
    from agentic_os.user_context import resolve   # noqa: PLC0415
    from . import context_keys as ck   # noqa: PLC0415
    sups = {s.capability_id: s for s in ck.context_supports()}

    def fn(capability_id: str, facts: Optional[Mapping[str, Any]] = None) -> Any:
        return resolve(sups[capability_id], store.list(), facts=dict(facts or {}))
    return fn


def _result(r: Any) -> Tuple[str, Dict[str, Any]]:
    """``(kind, receipt)`` of a gateway result: ``pending`` (a person must decide), ``done`` (the receipt), or ``error``."""
    from agentic_os.agent_gateway.contracts import GatewayStatus   # noqa: PLC0415
    if r.status is GatewayStatus.PENDING_APPROVAL:
        return "pending", {}
    if r.status is GatewayStatus.OK and isinstance(r.output, dict):
        return "done", dict(r.output)
    if r.status is GatewayStatus.ERROR and ":" in (r.error or ""):
        code, _, eid = r.error.partition(":")
        if code in ("outcome_unknown", "absent_at_reconcile"):                # an effect whose outcome is not (or no longer) in doubt-free: the receipt is on the boundary
            return "done", {"state": "unknown_outcome" if code == "outcome_unknown" else "failed", "code": code, "effect_id": eid, "executed": False}
    return "error", {"code": r.error or r.decision.reason or r.status.value}


class LeadWorker:
    def __init__(self, *, config: W1Config, store: W1Store, call: GatewayCaller, identity: Any, consent: Any, context: Callable[..., Any],
                 clock: Callable[[], float] = time.time, fetch_lead: Optional[Callable[[str], Mapping[str, Any]]] = None) -> None:
        self.cfg, self.store, self.call, self.identity, self.consent, self.context = config, store, call, identity, consent, context
        self.clock, self.fetch_lead = clock, fetch_lead

    # ── the webhook-triggered entry point ────────────────────────────────────────────────────────────
    def run_once(self, inbox: DurableEventInbox, worker: str = "w1-worker", limit: int = 100) -> Dict[str, int]:
        return inbox.process(self.handle, worker, limit=limit)

    def handle(self, claim: ClaimedEvent) -> None:
        kind, payload = parse_event(claim.event, fetch_lead=self.fetch_lead)
        t = self.cfg.tenant
        if kind == "lead":
            lid = lead_id_for(t, payload.source, payload.external_id)
            if self.store.add_lead(lid, t, payload):
                self.store.note(t, lid, "received", source=payload.source, event_id=claim.event.event_id, utm=dict(payload.utm))
            self.advance(lid)
        else:
            self.convert(payload)

    # ── the step machine (idempotent: safe to call again after an approval, a restart or a retry) ──────
    def advance(self, lead_id: str, *, protocol: str = "webhook") -> dict:
        t, lead = self.cfg.tenant, self.store.lead(lead_id)
        if lead is None:
            raise KeyError(lead_id)
        if lead["state"] in ("received",):
            self._identify(lead)
            lead = self.store.lead(lead_id)
        if lead["state"] in ("identity_parked", "rejected"):
            return lead
        self._record_consent(lead)
        if not lead["person_ref"] and not self._crm(lead, "person", protocol):
            return self.store.lead(lead_id)
        lead = self.store.lead(lead_id)
        if lead["person_ref"] and not lead["opp_ref"] and not self._crm(lead, "opportunity", protocol):
            return self.store.lead(lead_id)
        lead = self.store.lead(lead_id)
        if lead["opp_ref"] and lead["qualification"] is None:
            self._qualify(lead)
            lead = self.store.lead(lead_id)
        if lead["qualification"] and lead["state"] in ("qualified", "needs_info") and not self.store.followups(t, lead_id=lead_id):
            self.plan_followup(lead_id, protocol=protocol)
        return self.store.lead(lead_id)

    def _identify(self, lead: dict) -> None:
        from runtime_contracts.business import ContactPoint, ContactPointError   # noqa: PLC0415
        t, pts, rejected = self.cfg.tenant, [], []
        for make, raw in ((ContactPoint.email, lead["email"]), (ContactPoint.phone, lead["phone"])):
            if raw:
                try:
                    pts.append(make(raw))
                except ContactPointError:
                    rejected.append(raw)                          # a malformed phone is reported, not guessed at
        obs = self.identity.observe(t, points=pts, bindings=[(lead["source"], lead["external_id"])], name=lead["name"], evidence_ref=lead["lead_id"],
                                    actor="w1", rejected=rejected)
        if obs.state in ("parked", "conflict", "no_keys"):
            self.store.update_lead(lead["lead_id"], state="identity_parked")
            self.store.note(t, lead["lead_id"], "identity_parked", state=obs.state, item=obs.parked_item, ladder=obs.ladder)
            return
        self.store.update_lead(lead["lead_id"], state="identified", entity_id=obs.entity_id or "")
        self.store.note(t, lead["lead_id"], "identity_resolved", state=obs.state, entity=obs.entity_id)

    def _record_consent(self, lead: dict) -> None:
        """What the form said, as a consent record, once: nothing is inferred. A form that asked for nothing records nothing."""
        t = self.cfg.tenant
        for channel, purposes in (lead["consent"] or {}).items():
            for purpose in purposes or ():
                if not self.consent.check(t, lead["email"], channel, purpose).allowed:
                    try:
                        self.consent.grant(t, lead["email"], channel, purpose, source="web_form", evidence_ref=lead["lead_id"],
                                           captured_via=self.cfg.consent_binding.get(channel, ""))
                    except Exception:  # noqa: BLE001 - a suppression recorded earlier stays in force; the check at send time says so
                        pass

    def _route(self, role: str) -> str:
        return self.store.route(self.cfg.tenant, role)

    def _crm(self, lead: dict, what: str, protocol: str) -> bool:
        t, bid = self.cfg.tenant, self._route("crm")
        if not bid:
            self.store.note(t, lead["lead_id"], "crm_not_routed")
            return False
        grant = {"grant_id": self.cfg.crm_grant_id} if self.cfg.crm_grant_id else {}
        if what == "person":
            first, _, last = lead["name"].partition(" ")
            args = dict(binding_id=bid, email=lead["email"], first=first, last=last, phone=lead["phone"], source=lead["source"], lead_ref=lead["lead_id"],
                        idempotency_key=f"w1-{lead['lead_id']}-person", **grant)
            cap, col = "crm.person.upsert", "person_ref"
        else:
            args = dict(binding_id=bid, person_ref=lead["person_ref"], name=f"Enquiry from {lead['name'] or lead['email']}", stage="NEW", lead_ref=lead["lead_id"],
                        idempotency_key=f"w1-{lead['lead_id']}-opportunity", **grant)
            cap, col = "crm.opportunity.create", "opp_ref"
        kind, rc = _result(self.call(protocol, self.cfg.worker_subject, t, cap, args))
        if kind == "pending":
            self.store.note(t, lead["lead_id"], f"crm_{what}_awaiting_approval", effect=effect_id_for(t, bid, args["idempotency_key"]))
            return False
        if kind == "done" and rc.get("executed"):
            self.store.update_lead(lead["lead_id"], **{col: rc["provider_ref"]})
            self.store.note(t, lead["lead_id"], f"crm_{what}", ref=rc["provider_ref"], receipt=_brief(rc))
            return True
        if rc.get("code") in ("approval_rejected", "approval_revoked"):
            self.store.update_lead(lead["lead_id"], state="rejected")            # a person said no to writing this lead: the workflow stops there, once
            self.store.note(t, lead["lead_id"], f"crm_{what}_declined", code=rc.get("code"))
            return False
        self.store.note(t, lead["lead_id"], f"crm_{what}_not_done", code=rc.get("code"), state=rc.get("state"))
        return False

    def _qualify(self, lead: dict) -> None:
        from .proposals import score_lead   # noqa: PLC0415
        t = self.cfg.tenant
        res = self.context("acquisition.lead_qualification")
        q = score_lead(res, {**lead["fields"], "name": lead["name"], "email": lead["email"]})
        by_entry = {c["entry_id"]: c.get("value") or {} for c in (getattr(res, "conventions", []) or [])}
        q["missing_fields"] = sorted({str((by_entry.get(u["entry_id"]) or {}).get("when", {}).get("field", u["criterion"])) for u in q["unknown"]})
        verdict = {"needs_attention": "needs_attention", "no_criteria": "no_criteria", "not_qualified": "not_qualified", "qualified_on_required": "qualified"}[q["status"]]
        unknown_ids = {u["criterion"] for u in q["unknown"]}
        if verdict == "not_qualified" and q["required_not_met"] and all(r["criterion"] in unknown_ids for r in q["required_not_met"]):
            verdict = "needs_info"                      # nothing required is contradicted: the lead did not say, so the follow-up asks
        self.store.update_lead(lead["lead_id"], qualification=q, state=verdict)
        self.store.note(t, lead["lead_id"], "qualified", verdict=verdict, score=q["score"], max_score=q["max_score"], cites=q["criteria_cited"],
                        unknown=[u["criterion"] for u in q["unknown"]])

    # ── the follow-up ────────────────────────────────────────────────────────────────────────────────
    def plan_followup(self, lead_id: str, *, protocol: str = "webhook", attempt: int = 1) -> Optional[dict]:
        """Propose a follow-up from the person's context; refuse to propose one the consent, the route or the context rules out."""
        from .proposals import propose_outreach   # noqa: PLC0415
        t, lead = self.cfg.tenant, self.store.lead(lead_id)
        channels = [c for c in ("email",) if self._route(f"messaging.{c}")]
        purposes = ("service",) if self._missing(lead) else ("sales_followup",)
        available = [c for c in channels if any(self.consent.check(t, lead["email"], c, p, binding_id=self._route(f"messaging.{c}")).allowed for p in purposes)]
        res = self.context("operations.customer_comms")
        facts = {"comms.sent_last_7d": self.cfg.weekly_sent(lead["email"]), "customer.timezone": str(lead["fields"].get("timezone") or "")}
        facts = {k: v for k, v in facts.items() if v is not None}
        prop = propose_outreach(res, now=self.clock(), facts=facts, channels_available=available)
        if not available:
            sup = self.consent.is_suppressed(t, [lead["email"]], "email")
            prop["blocked"] = prop.get("blocked", []) + [{"code": "suppressed" if sup else "no_consent", "reason": "no channel the person agreed to and the provider allows"}]
            prop["proposable"] = False
        if not prop["proposable"]:
            self.store.note(t, lead_id, "followup_not_proposed", blocked=prop["blocked"])
            return None
        channel = prop["channel"]
        missing = self._missing(lead)
        klass, purpose = ("missing_info_request", "service") if missing else ("lead_followup", "sales_followup")
        route = self._route(f"messaging.{channel}")
        grant = self.cfg.standing_policy_id if (klass == "missing_info_request" and prop["standing_eligible"]) else ""
        first = (lead["name"] or "there").split(" ")[0]
        body = (f"Hello {first}, thanks for your enquiry. To help you, could you tell us your {', '.join(missing)}?" if missing
                else f"Hello {first}, thanks for your enquiry. We would like to arrange a short call about it. When suits you?")
        key = f"w1-{lead_id}-followup-{attempt}"
        args = dict(binding_id=route, subject=lead["email"], channel=channel, purpose=purpose, message_class=klass, body=body, idempotency_key=key,
                    lead_ref=lead_id, **({"grant_id": grant} if grant else {}))
        not_before = float(prop["send_not_before"] or self.clock())
        self.store.add_followup(key, t, lead_id, args, prop, not_before, "queued")
        self.store.note(t, lead_id, "followup_planned", channel=channel, klass=klass, not_before=prop["send_not_before_iso"], standing=bool(grant),
                        needs_person=prop["requires_person_approval"] or not grant)
        if not_before <= self.clock():
            self.dispatch(key, protocol=protocol)
        return self.store.followup(key)

    @staticmethod
    def _missing(lead: dict) -> List[str]:
        return list((lead.get("qualification") or {}).get("missing_fields", []))

    def dispatch(self, fid: str, *, protocol: str) -> dict:
        """Send (or park for approval) a planned follow-up through the gateway. Re-resolves the route first: a follow-up planned for a connection the
        workflow no longer uses is superseded, never sent through the old one."""
        t, fu = self.cfg.tenant, self.store.followup(fid)
        lead = self.store.lead(fu["lead_id"])
        role = f"messaging.{fu['args']['channel']}"
        if fu["args"]["binding_id"] != self._route(role):
            self.store.update_followup(fid, state="superseded", code="route_changed")
            self.store.note(t, fu["lead_id"], "followup_superseded", old=fu["args"]["binding_id"], new=self._route(role))
            return self.store.followup(fid)
        kind, rc = _result(self.call(protocol, self.cfg.worker_subject, t, "comms.send", fu["args"]))
        return self._record_followup(fid, lead["lead_id"], kind, rc)

    def _record_followup(self, fid: str, lead_id: str, kind: str, rc: Dict[str, Any]) -> dict:
        t = self.cfg.tenant
        if kind == "pending":
            self.store.update_followup(fid, state="awaiting_approval")
            self.store.note(t, lead_id, "followup_awaiting_approval", followup=fid)
        elif kind == "done":
            state = {"sent": "sent", "confirmed": "sent", "unknown_outcome": "outcome_unknown", "refused": "refused", "failed": "failed"}.get(rc.get("state"), "failed")
            self.store.update_followup(fid, state=state, code=rc.get("code", ""), receipt=rc)
            self.store.note(t, lead_id, f"followup_{state}", code=rc.get("code"), receipt=_brief(rc))
            if state == "sent":
                self.store.update_lead(lead_id, state="contacted")
        else:
            self.store.update_followup(fid, state="failed", code=rc.get("code", "error"))
            self.store.note(t, lead_id, "followup_failed", code=rc.get("code"))
        return self.store.followup(fid)

    # ── conversion ───────────────────────────────────────────────────────────────────────────────────
    def convert(self, ev: Mapping[str, Any], *, protocol: str = "webhook") -> Optional[dict]:
        t = self.cfg.tenant
        lead = self.store.lead_by_email(t, ev["email"])
        if lead is None or not lead["opp_ref"]:
            return None                                                   # a conversion for nobody we know moves nothing
        stage, bid = CONVERSION_STAGES[ev["type"]], self._route("crm")
        grant = {"grant_id": self.cfg.crm_grant_id} if self.cfg.crm_grant_id else {}
        args = dict(binding_id=bid, opportunity_ref=lead["opp_ref"], stage=stage, lead_ref=lead["lead_id"], idempotency_key=f"w1-{lead['lead_id']}-conv-{ev['event_id']}", **grant)
        kind, rc = _result(self.call(protocol, self.cfg.worker_subject, t, "crm.opportunity.update_stage", args))
        if kind == "done" and rc.get("executed"):
            self.store.update_lead(lead["lead_id"], stage=stage, state="converted" if stage == "WON" else lead["state"])
            self.store.note(t, lead["lead_id"], "converted", stage=stage, receipt=_brief(rc))
        else:
            self.store.note(t, lead["lead_id"], "conversion_not_done", stage=stage, outcome=kind, code=rc.get("code"))      # (was kind=kind: a TypeError when the move waited for approval)
        return rc or None


def _brief(rc: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: rc.get(k) for k in ("effect_id", "state", "code", "provider_ref", "authority", "operation", "entry_point") if k in rc}


# ═══ the scheduled entry point ══════════════════════════════════════════════════════════════════════
class FollowupQueue:
    """Dispatches follow-ups that were planned for later (quiet hours, business hours). Each is a fresh gateway call at the moment it is due:
    consent, the grant, the approval, the connection and the kill switch are read then, not when the follow-up was planned."""

    def __init__(self, worker: LeadWorker) -> None:
        self.worker = worker

    def tick(self, now: Optional[float] = None) -> List[dict]:
        now = self.worker.clock() if now is None else now
        out = []
        for fu in self.worker.store.followups(self.worker.cfg.tenant, state="queued"):
            if fu["not_before"] <= now:
                out.append(self.worker.dispatch(fu["id"], protocol="scheduler"))
        return out


# ═══ the Sidekick entry point ═══════════════════════════════════════════════════════════════════════
class SidekickFollowup:
    """What Sidekick shows and what applying it does. ``proposals`` are the follow-ups waiting for a person, each with the card (cost, window,
    consent, connection), the person's own entries that shaped it and the message. ``apply`` is called only from a route that needs the person's
    own session: it records the person's approval of exactly that message and then sends it as an ordinary gateway call."""

    def __init__(self, worker: LeadWorker, boundary: Any) -> None:
        self.worker, self.boundary = worker, boundary

    def proposals(self) -> List[dict]:
        t, out = self.worker.cfg.tenant, []
        for fu in self.worker.store.followups(t, state="awaiting_approval"):
            row = self.boundary.approvals.get(t, fu["effect_id"])
            card = json.loads(row["card"]) if row else {}
            lead = self.worker.store.lead(fu["lead_id"])
            out.append({"followup_id": fu["id"], "effect_id": fu["effect_id"], "lead": {"id": lead["lead_id"], "name": lead["name"], "stage": lead["stage"] or "NEW"},
                        "message": fu["args"]["body"], "channel": fu["args"]["channel"], "message_class": fu["args"]["message_class"], "purpose": fu["args"]["purpose"],
                        "card": card, "provenance": fu["proposal"].get("provenance"), "qualification": lead["qualification"] and {
                            "verdict": lead["state"], "cites": lead["qualification"]["criteria_cited"], "score": lead["qualification"]["score"]}})
        return out

    def apply(self, effect_id: str, *, person: str, note: str = "") -> dict:
        t = self.worker.cfg.tenant
        fu = self.worker.store.followup_by_effect(effect_id)
        if fu is None:
            raise KeyError(effect_id)
        self.boundary.approve(t, effect_id, approver=person, note=note)
        kind, rc = _result(self.worker.call("sidekick", f"sidekick:{person}", t, "comms.send", fu["args"]))
        self.worker._record_followup(fu["id"], fu["lead_id"], kind, rc)
        return rc

    def reject(self, effect_id: str, *, person: str, note: str = "") -> dict:
        fu = self.worker.store.followup_by_effect(effect_id)
        self.boundary.reject(self.worker.cfg.tenant, effect_id, approver=person, note=note)
        self.worker.store.update_followup(fu["id"], state="rejected", code="rejected_by_person")
        self.worker.store.note(self.worker.cfg.tenant, fu["lead_id"], "followup_rejected", by=person)
        return {"state": "rejected"}


# ═══ the mission entry point ════════════════════════════════════════════════════════════════════════
def mission_operator(call: GatewayCaller, tenant: str, subject: str = "mission:w1") -> Any:
    """An ``Operator`` a mission node can invoke: ``comms.send`` and the CRM writes become gateway calls labelled ``mission``. A mission that sends
    through this operator has the same decision as any other entry point; a mission-native sender that does not use it is a separate path (see the docs)."""
    from agentic_os.mission.operator_sdk import Operator, capability   # noqa: PLC0415
    from agentic_os.agent_gateway.outbound_capabilities import OUTBOUND_CAPABILITIES, READ_CAPABILITIES   # noqa: PLC0415

    def make(name: str):
        def run(inputs: dict) -> dict:
            r = call("mission", subject, tenant, name, dict(inputs))
            kind, rc = _result(r)
            return {"status": {"pending": "pending_approval", "done": "ok", "error": "error"}[kind], **rc}
        return run
    return Operator("w1", [capability(n, make(n), provides=[n], operator="w1") for n in (*OUTBOUND_CAPABILITIES, *READ_CAPABILITIES)])
