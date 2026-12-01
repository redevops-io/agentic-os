"""Workflow W3 as a service: a generated file -> a person's approval of those exact bytes -> a Postiz draft or scheduled post -> a tracked link -> a lead in W1 with its
campaign attribution.

``publishing.py`` holds the parts (the policy, the adapter, the ledger, the card); this module puts them behind the generic integration UI contract
(``docs/integrations/UI_CONTRACTS.md``) and the workflow's own read, which publication a lead came from. It adds no route and no screen: the descriptors, the typed approval
card (``aos.approval-card/publication/v1``), the timeline provider and the roles are data a generic UI renders.

FIXTURE-TESTED: nothing here ran against Postiz or a social platform. See ``docs/integrations/W3.md``.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .outbound import effect_from_json, effect_id_for
from .publishing import (
    CAPABILITIES, OPERATION, PublicationLedger, PublishingPolicy, idempotency_key_for, publication_id, publication_rows, tag_link, typed_publication_card,
)

SOURCE = "publishing"
APP = "Social publishing"
ROLE = "social.publish"
#: ``(label, effect, card, standing authority, roles)`` as ``ui_api.CAPABILITY_LABELS`` has them: a post is a publication, has its own typed card and no standing authority
CAPABILITY_LABELS: Dict[str, Tuple[str, str, str, Optional[str], List[str]]] = {
    "social.post.draft": ("Save a post as a draft", "publication", "publication", None, [ROLE]),
    "social.post.schedule": ("Schedule a post", "publication", "publication", None, [ROLE]),
}
SUBJECT = "sidekick:person:owner"


@dataclass(frozen=True)
class Proposal:
    pub_id: str
    effect_id: str
    key: str
    status: str                     # the gateway's: pending_approval | ok | error
    state: str                      # the receipt's state, or pending_approval, or refused
    code: str
    link: str
    result: Any = None


class PublishingService:
    """``base`` is the boundary's world: the stores and the boundary (``tenant``, ``bindings``, ``standing``, ``store``, ``approvals``, ``boundary``, ``outbox``, ``consent``,
    ``status``, ``secrets``); the others are W3's own. ``call`` is the gateway caller: every proposal is an ordinary gateway call labelled with its entry point."""

    def __init__(self, base: Any, *, policy: PublishingPolicy, ledger: PublicationLedger, call: Any, w1: Any, tenant: str,
                 clock: Callable[[], float] = time.time, idempotency_path: Optional[str] = None) -> None:
        for n in ("bindings", "standing", "store", "approvals", "boundary", "outbox", "consent", "status", "secrets"):
            setattr(self, n, getattr(base, n, None))
        self.policy, self.ledger, self.call, self.w1, self.tenant, self.clock = policy, ledger, call, w1, tenant, clock
        self.idempotency_path = idempotency_path
        self.approval_source = PublicationApprovalSource(self)

    # ── propose, and run what a person approved ──────────────────────────────────────────────────────
    def propose(self, mode: str, *, binding_id: str, asset: Mapping[str, str], channel_ref: str, text: str, scheduled_for: str = "", link: str = "", campaign: str = "",
                utm: Optional[Mapping[str, str]] = None, protocol: str = "sidekick", subject: str = SUBJECT) -> Proposal:
        """One publication. The key is derived (file, connection, channel, time, mode), so proposing the same thing again, from anywhere, is the same effect. A ``link`` is
        tagged with its campaign and with this publication's id (``utm_content``), and goes into the text the person approves."""
        if mode not in ("draft", "schedule"):
            raise ValueError("mode is draft or schedule")
        key = idempotency_key_for(self.tenant, binding_id, mode, asset["sha256"], channel_ref, scheduled_for if mode == "schedule" else "")
        pid, tracked, tags = publication_id(key), "", dict(utm or {})
        if link:
            kind = self._kind(binding_id, channel_ref)
            tags = {"utm_source": kind, "utm_medium": "social", "utm_campaign": campaign or "w3", "utm_content": pid, **tags}
            tracked = tag_link(link, **tags)
            text = text.replace("{link}", tracked) if "{link}" in text else f"{text}\n{tracked}"
        args: Dict[str, Any] = {"binding_id": binding_id, "text": text, "channel_ref": channel_ref, "asset": dict(asset), "idempotency_key": key}
        if mode == "schedule":
            args["scheduled_for"] = scheduled_for
        if tags and link:
            args["utm"] = tags
        r = self.call(protocol, subject, self.tenant, f"social.post.{mode}", args)
        eid = effect_id_for(self.tenant, binding_id, key)
        if self.approvals.get(self.tenant, eid) is not None or self.outbox.get(eid) is not None:       # an effect exists (a refusal before one leaves nothing to record)
            from .publishing import canonical_when   # noqa: PLC0415
            self.ledger.record(pub_id=pid, tenant=self.tenant, binding_id=binding_id, effect_id=eid, mode=mode, asset_sha256=asset["sha256"], asset_id=asset["asset_id"],
                               channel_ref=channel_ref, channel_kind=self._kind(binding_id, channel_ref), scheduled_for=canonical_when(scheduled_for) if mode == "schedule" else "",
                               utm=tags if link else {}, entry_point=protocol)
        out = r.output or {}
        state = out.get("state") or ("pending_approval" if r.status.value == "pending_approval" else "error")
        return Proposal(pid, eid, key, r.status.value, state, out.get("code") or (r.error or ""), tracked, r)

    def execute(self, effect_id: str, *, protocol: str = "sidekick", subject: str = SUBJECT) -> Proposal:
        """The same call again, after a person approved: the approval is spent by the single-use door and the post is made once. The arguments are read back from the stored effect."""
        e = effect_from_json(self.approvals.get(self.tenant, effect_id)["effect"])
        p = e.payload
        args: Dict[str, Any] = {"binding_id": e.binding_id, "text": p["text"], "channel_ref": p["channel_ref"], "asset": {"asset_id": p["asset"]["asset_id"], "sha256": p["asset"]["sha256"]},
                                "idempotency_key": e.idempotency_key}
        if p.get("scheduled_for"):
            args["scheduled_for"] = p["scheduled_for"]
        if p.get("utm"):
            args["utm"] = p["utm"]
        r = self.call(protocol, subject, self.tenant, f"social.post.{p['mode']}", args)
        out = r.output or {}
        return Proposal(publication_id(e.idempotency_key), effect_id, e.idempotency_key, r.status.value, out.get("state") or "error", out.get("code") or (r.error or ""), "", r)

    def _kind(self, binding_id: str, channel_ref: str) -> str:
        for c in self.policy.channels(self.tenant, binding_id):
            if str(c.get("id")) == channel_ref:
                return str(c.get("kind") or c.get("identifier") or "").split("-", 1)[0].lower()
        return "social"

    # ── which publication a lead came from ───────────────────────────────────────────────────────────
    def attribution(self) -> Dict[str, Any]:
        """Leads grouped by the publication their ``utm_content`` names, with the publication's own state; the rest by source. Read-only."""
        t = self.tenant
        pubs = {p["pub_id"]: p for p in self.ledger.all(t)}
        leads = self.w1.leads(t) if self.w1 is not None else []
        by_pub: Dict[str, List[str]] = {}
        loose, by_source = [], {}
        for l in leads:
            utm = l.get("utm") or {}
            src = utm.get("utm_source") or l.get("source") or "unknown"
            by_source[src] = by_source.get(src, 0) + 1
            if utm.get("utm_content") in pubs:
                by_pub.setdefault(utm["utm_content"], []).append(l["lead_id"])
            else:
                loose.append(l["lead_id"])
        rows = []
        for pid, p in pubs.items():
            try:
                rc = self.boundary.receipt(t, p["effect_id"])
                state, ref = rc["state"], rc["provider_ref"]
            except KeyError:
                state, ref = "awaiting_approval", ""
            rows.append({"pub_id": pid, "asset_sha256": p["asset_sha256"], "asset_id": p["asset_id"], "channel_ref": p["channel_ref"], "channel_kind": p["channel_kind"], "mode": p["mode"],
                         "scheduled_for": p["scheduled_for"] or None, "state": state, "postiz_ref": ref, "utm": p["utm"], "leads": len(by_pub.get(pid, [])), "lead_ids": by_pub.get(pid, [])})
        return {"publications": rows, "unattributed_leads": loose, "by_source": by_source, "leads": len(leads)}

    # ── what the generic integration UI reads (docs/integrations/UI_CONTRACTS.md section 9) ───────────
    ROLES = ((ROLE, "Social publishing", CAPABILITIES, ("postiz",)),)

    def roles(self) -> List[Dict[str, Any]]:
        return [{"id": rid, "label": label, "capabilities": list(caps), "providers": list(provs)} for rid, label, caps, provs in self.ROLES]

    def route(self, role: str) -> str:
        return self.w1.route(self.tenant, role)

    def set_route(self, role: str, binding_id: str, actor: str) -> None:
        self.w1.set_route(self.tenant, role, binding_id, actor=actor)

    def route_history(self, role: str) -> List[Dict[str, Any]]:
        return self.w1.route_rows(self.tenant, role)

    def queued_for(self, role: str, binding_id: str) -> List[Dict[str, Any]]:
        """What waits for a person on the connection about to be replaced: an approval given for it ends with the switch (the fingerprint changes), and says so."""
        return [{"kind": "approval", "id": p["effect_id"], "consequence": "It is not posted through either connection. Propose it again for the new one."}
                for p in self.approvals.pending(self.tenant) if p["binding_id"] == binding_id and p["operation"] == OPERATION]

    def capability_descriptors(self) -> List[Dict[str, Any]]:
        from . import ui_api   # noqa: PLC0415
        from agentic_os.agent_gateway import outbound_capabilities as oc   # noqa: PLC0415
        from agentic_os.agent_gateway import publishing_capabilities as pc   # noqa: PLC0415
        roles = self.roles()
        out = []
        for m in (*oc.MANIFESTS, *pc.MANIFESTS):
            label, effect, card, standing, _ = CAPABILITY_LABELS.get(m.name) or ui_api.CAPABILITY_LABELS.get(m.name, (m.name, "record_write", "generic", None, []))
            if m.name == "social.post.publish":
                label, effect = "Publish a post", "publication"
            out.append({"id": m.name, "label": label, "summary": m.description.split(". ")[0], "effect": effect, "approval": "mandatory", "card": card, "standing_authority": standing,
                        "roles": [r["id"] for r in roles if m.name in r["capabilities"]]})
        return out

    @property
    def timelines(self) -> Dict[str, Any]:
        return {"publication": PublicationTimeline(self)}


class PublicationTimeline:
    """What happened to each publication, in words: proposed, approved, handed to Postiz, and the leads that came from it."""
    label, subject_label = "Posts", "Post"

    def __init__(self, svc: PublishingService) -> None:
        self.svc = svc

    def _row(self, p: Mapping[str, Any]) -> Dict[str, Any]:
        s = self.svc
        try:
            state = s.boundary.receipt(s.tenant, p["effect_id"])["state"]
        except KeyError:
            row = s.approvals.get(s.tenant, p["effect_id"])
            state = {"pending": "awaiting_approval", "rejected": "rejected", "revoked": "rejected"}.get(row["status"] if row else "", "approved")
        return {"id": p["pub_id"], "label": f"{p['channel_kind']} {p['mode']} {p['asset_id'][:8]}", "state": state, "state_label": state.replace("_", " ").capitalize(), "updated_at": None}

    def subjects(self, q: str = "") -> List[Dict[str, Any]]:
        rows = [self._row(p) for p in self.svc.ledger.all(self.svc.tenant)]
        return [r for r in rows if q.lower() in r["label"].lower()] if q else rows

    def events(self, pub_id: str) -> Optional[Dict[str, Any]]:
        s = self.svc
        p = s.ledger.get(s.tenant, pub_id)
        if p is None:
            return None
        events = []
        for i, r in enumerate(s.approvals.audit_rows(s.tenant, p["effect_id"])):
            events.append({"seq": i, "at": r["at"], "kind": r["phase"], "title": f"{r['phase'].replace('_', ' ').capitalize()}: {r['code']}", "tone": "neutral", "detail": [], "ref": None})
        att = next((x for x in s.attribution()["publications"] if x["pub_id"] == pub_id), None)
        summary = [{"label": "Channel", "value": f"{p['channel_kind']} ({p['channel_ref']})"}, {"label": "File SHA-256", "value": p["asset_sha256"]},
                   {"label": "Leads from this post", "value": str((att or {}).get("leads", 0))}]
        row = self._row(p)
        return {"subject": {"id": pub_id, "label": row["label"], "state": row["state"], "state_label": row["state_label"], "summary": summary}, "events": events}


class PublicationApprovalSource:
    """Plugs into ``ApprovalCenter.sources``: the cards of the posts waiting for a person (typed ``aos.approval-card/publication/v1``, with the same facts as rows), the ones
    decided, and the decision. Approving records the approval for exactly that content and then runs the post once (the same gateway call, labelled ``sidekick``)."""

    def __init__(self, svc: PublishingService) -> None:
        self.svc = svc

    def _card_for(self, person: Any, effect_id: str) -> Optional[Any]:
        from agentic_os.projects.approval_center import Card   # noqa: PLC0415
        s, t = self.svc, self.svc.tenant
        row = s.approvals.get(t, effect_id)
        if row is None:
            return None
        e = effect_from_json(row["effect"])
        if e.operation != OPERATION or "asset" not in e.payload:
            return None
        stored = json.loads(row["card"] or "{}")
        typed = typed_publication_card(stored, e, s.policy)
        waiting = row["status"] == "pending"
        rec = s.boundary.receipt(t, effect_id) if s.outbox.get(effect_id) else None
        state = "pending" if waiting else {"approved": "approved", "rejected": "rejected", "revoked": "rejected", "consumed": "executed_verified"}.get(row["status"], row["status"])
        if row["status"] in ("rejected", "revoked"):
            pass
        elif rec and rec["state"] in ("sent", "confirmed"):
            state = "executed_verified"
        elif rec and rec["state"] == "unknown_outcome":
            state = "outcome_unknown"
        elif rec and rec["state"] in ("refused", "failed"):
            state = "failed"
        words = {"pending": "Waiting for you", "approved": "Approved", "rejected": "Rejected", "executed_verified": "Done", "outcome_unknown": "Handed over, outcome not confirmed",
                 "failed": "Refused or failed"}[state]
        p = e.payload
        what = f"Schedule a post on {p.get('channel_name')} for {p.get('scheduled_for')}" if p.get("mode") == "schedule" else f"Save a draft post for {p.get('channel_name')}"
        c = Card(source=SOURCE, id=effect_id, title=what, application=APP, state=state, state_words=words, tenant=t, requested_by=row["proposer"], created_at=row["created"],
                 expires_at=row["expires"] or None, waiting=waiting, digest=row["digest"] if waiting else "")
        c.changes = publication_rows(e, typed)
        c.typed = typed
        c.technical = json.dumps({"effect_id": effect_id, "content_digest": row["digest"], "operation": e.operation, "binding_id": e.binding_id, "asset_sha256": p["asset"]["sha256"]}, indent=2)
        c.decisions = (["reject"] if typed["blocking"] else ["approve", "reject"]) if waiting else []
        if waiting and typed["blocking"]:
            c.blocked = "It cannot go as it stands: " + ", ".join(typed["blocking"])
        if not waiting and rec:
            c.outcome = [x for x in (("Result", words), ("Decided by", row["approver"]), ("State at the provider", rec["state"]), ("Authority", f"{rec['authority']['kind']} {rec['authority']['id']}"),
                                    ("Provider reference", rec["provider_ref"]), ("Code", rec["code"])) if x[1]]
        return c

    def _ids(self) -> List[str]:
        s, t = self.svc, self.svc.tenant
        with s.approvals._db.tx() as c:
            return [r["effect_id"] for r in c.execute("SELECT effect_id FROM approvals WHERE tenant=? ORDER BY created DESC", (t,))]

    def cards(self, person: Any, *, recent: int = 20) -> Tuple[List[Any], List[Any]]:
        mine = [c for c in (self._card_for(person, i) for i in self._ids()) if c]
        return [c for c in mine if c.waiting], [c for c in mine if not c.waiting][:recent]

    def card(self, person: Any, record_id: str) -> Optional[Any]:
        return self._card_for(person, record_id)

    def decide(self, person: Any, record_id: str, *, decision: str, digest: str) -> None:
        s, t = self.svc, self.svc.tenant
        who = f"person:{person.principal}"
        if decision == "reject":
            s.boundary.reject(t, record_id, approver=who)
            return
        row = s.approvals.get(t, record_id)
        if row is not None and digest and digest != row["digest"]:
            raise PermissionError("the post changed since you saw it: reload the card")
        s.boundary.approve(t, record_id, approver=who)
        s.execute(record_id)


def publishing_operator(call: Any, tenant: str, subject: str = "mission:w3") -> Any:
    """An ``Operator`` a mission node can invoke: the two publishing capabilities as gateway calls labelled ``mission`` (the same decision as any other entry point)."""
    from agentic_os.mission.operator_sdk import Operator, capability   # noqa: PLC0415
    from .w1 import _result   # noqa: PLC0415

    def make(name: str):
        def run(inputs: dict) -> dict:
            r = call("mission", subject, tenant, name, dict(inputs))
            kind, rc = _result(r)
            return {"status": {"pending": "pending_approval", "done": "ok", "error": "error"}[kind], **rc}
        return run
    return Operator("w3", [capability(n, make(n), provides=[n], operator="w3") for n in CAPABILITIES])
