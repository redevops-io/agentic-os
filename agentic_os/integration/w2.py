"""Workflow W2: omnichannel customer communication through the customer's own Chatwoot inbox, on the outbound boundary.

    signed Chatwoot webhook (``message_created``) -> verified, deduplicated (the durable inbox) -> mapped to an ``InteractionEvent`` -> the conversation recorded
      -> an inbound STOP / unsubscribe writes the suppression and revokes consent FIRST, before anything else is done and before any draft exists
      -> identity by contact-point key (``IdentityStore.observe``; an ambiguous contact is parked, never merged)
      -> the person's ``escalate.rules`` (``route_escalation``): a match hands the conversation to the named owner (``support.conversation.assign`` + a private note), no reply is drafted
      -> else a DRAFT (deterministic template, or a model only through the person's egress authorization) written as a PRIVATE note (``support.note.create``)
      -> the reply (``comms.send``): a person approves exactly that text, or a standing policy covers a routine class (acknowledgement, missing-info request, appointment confirmation)
      -> a receipt; a human who answers in Chatwoot supersedes any draft still waiting.

Every effect on Chatwoot or a customer is a gateway call (``w1.GatewayCaller``): the worker, the scheduler (``ReplyQueue``), Sidekick (``SidekickReply``) and a mission hold only the gateway.
The entry point is the ``protocol`` label on the request, which the boundary records and its decision ignores.

What the boundary adds for a conversation (``ConversationRules``, installed on the guard):
* the conversation must be one a verified webhook delivered, on the connection that delivered it, and the recipient must be that conversation's contact on that channel
  (a reply cannot be sent into another customer's conversation with this customer's consent);
* the 24 hour window is judged on the conversation's own last inbound message, never on what the sender declares (``ConversationRules.oracle``);
* WhatsApp in a production environment is **gated**: no draft is made and nothing is sent by this product, the conversation goes to a person (legal and provider-terms review pending);
* the Messenger and Instagram Human Agent tag is for a person's own reply, per approval, never a standing policy and never an automated draft; a draft with an unresolved placeholder
  cannot be sent; a non-service email must carry its unsubscribe line.

FIXTURE-TESTED: Chatwoot is ``chatwoot_sim``. The signing scheme is the documented one and is UNVERIFIED against a live Chatwoot; so are the channel names its payload carries and what it echoes back of
an idempotency marker (docs/integrations/W2.md).
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ._sqlite import SqliteFile
from .durable_inbox import ClaimedEvent, DurableEventInbox
from .outbound import effect_id_for
from .outbox import Effect, GuardDecision
from .w1 import GatewayCaller, _brief, _result
from .w2_drafts import PLACEHOLDER, UNSUBSCRIBE_RE, Draft, InfoRequest, KIND_MODEL, ModelDrafter, draft_reply

#: Chatwoot's channel class -> this product's channel id (an unlisted class is not supported: it is recorded, never answered)
CHANNEL_OF = {"Channel::Whatsapp": "whatsapp", "Channel::FacebookPage": "messenger", "Channel::Instagram": "instagram", "Channel::Telegram": "telegram", "Channel::Email": "email",
              "Channel::WebWidget": "web", "Channel::Sms": "sms", "Channel::TwilioSms": "sms"}
#: web widgets and SMS have no provider window here; the others are limited by their channel policy (provider_policy_table)
WHATSAPP_PRODUCTION_GATED = True        # owner decision 2026-11-30: no production WhatsApp automation until the legal / provider-terms review is done. There is deliberately no switch for it.
SERVICE_PURPOSES = ("service", "support", "appointment")

# ═══ the opt-out words ══════════════════════════════════════════════════════════════════════════════
_STOP_EXACT = {"stop", "stopp", "stop all", "stopall", "unsubscribe", "opt out", "opt-out", "optout", "remove me", "unsubscribe me", "do not contact me", "dont contact me",
               "don't contact me", "abmelden", "abbestellen", "desinscrire", "désabonner", "baja", "cancelar suscripcion", "cancelar suscripción"}
_STOP_START = re.compile(r"^(please\s+|pls\s+|bitte\s+)?(stop|stopp|unsubscribe|opt[\s-]?out|abmelden|abbestellen)\b", re.I)
_RESUME = {"start", "unstop", "subscribe", "resume"}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s'’-]", " ", (text or "").casefold().replace("’", "'"))).strip()


def opt_out_signal(text: str, channel: str = "") -> str:
    """``"exact"`` (the whole message is an opt-out word), ``"phrase"`` (a short message that starts with one: treated as an opt-out, and a person is told), ``"resume"`` (START and the
    like: never lifts a suppression by itself) or ``""``."""
    n = _norm(text)
    if n in _STOP_EXACT:
        return "exact"
    if n in _RESUME:
        return "resume"
    words = n.split()
    if len(words) <= 6 and _STOP_START.match(n):
        return "phrase"
    if channel == "email" and len(words) <= 12 and "unsubscribe" in words:
        return "phrase"
    return ""


# ═══ parsing a Chatwoot delivery ════════════════════════════════════════════════════════════════════
class BadEvent(ValueError):
    """The delivery is not a usable Chatwoot event. The inbox retries it and then moves it to the dead-letter queue."""


@dataclass(frozen=True)
class Inbound:
    tenant: str
    account: int
    conversation_id: int
    message_id: int
    inbox_id: int
    channel: str                       # whatsapp | messenger | instagram | telegram | email | web | sms
    direction: str                     # inbound (the customer) | outbound (an agent, a bot, a note)
    private: bool
    ours: bool                         # a message this product wrote (it carries the boundary's marker)
    text: str
    created_at: float
    name: str
    email: str
    phone: str
    identifier: str
    source_id: str
    contact_id: str                    # the inbox's own id of the contact: stable across conversations
    event_id: str
    interaction: Any                   # the promoted ``InteractionEvent``

    @property
    def ref(self) -> str:
        return f"{self.account}/{self.conversation_id}"


def _epoch(v: Any) -> float:
    if isinstance(v, bool):
        raise BadEvent("created_at is not a time")
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip().replace(" UTC", "+00:00").replace("Z", "+00:00")
        if re.fullmatch(r"\d+(\.\d+)?", s):
            return float(s)
        import datetime as _dt   # noqa: PLC0415
        try:
            d = _dt.datetime.fromisoformat(s)
        except ValueError:
            raise BadEvent("created_at is not a time") from None
        return (d if d.tzinfo else d.replace(tzinfo=_dt.timezone.utc)).timestamp()
    raise BadEvent("created_at is missing")


def _int(d: Mapping[str, Any], key: str) -> int:
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise BadEvent(f"{key} must be a whole number")
    return v


def contact_points(channel: str, *, email: str, phone: str, source_id: str, identifier: str) -> Tuple[List[Any], List[str]]:
    """The contact-point keys (I-2) a conversation's contact is known by on this channel, and the raw values that did not normalise. A contact is never keyed by a name."""
    from runtime_contracts.business import ContactPoint, ContactPointError   # noqa: PLC0415
    pts, rejected = [], []

    def add(make: Callable[[], Any], raw: str) -> None:
        try:
            pts.append(make())
        except ContactPointError:
            rejected.append(raw)
    if channel in ("whatsapp", "sms"):
        raw = phone or (("+" + source_id) if source_id.isdigit() else "")
        if raw:
            add(lambda: ContactPoint.phone(raw), raw)
        if email:
            add(lambda: ContactPoint.email(email), email)
    elif channel == "email":
        raw = email or source_id
        if raw:
            add(lambda: ContactPoint.email(raw), raw)
    elif channel in ("messenger", "instagram", "telegram"):
        if source_id:
            add(lambda: ContactPoint.handle(channel, source_id), source_id)
        if email:
            add(lambda: ContactPoint.email(email), email)
    else:                                                                  # a web widget: the session id is not an identity; an email the visitor gave is
        if email:
            add(lambda: ContactPoint.email(email), email)
    return pts, rejected


def subject_of(points: Sequence[Any], channel: str) -> str:
    """The recipient string consent and suppression are kept under: the contact's address on THAT channel (an email address, an E.164 number, a channel handle)."""
    want = {"whatsapp": "phone", "sms": "phone", "email": "email"}.get(channel, "handle")
    for p in points:
        if p.kind.value == want and (want != "handle" or p.channel == channel):
            return p.value
    return ""


def parse_event(event: Any, *, tenant: str) -> Tuple[str, Any]:
    """``("message", Inbound)`` for ``message_created``, ``("ignored", {event})`` for any other Chatwoot event. Raises :class:`BadEvent` for anything unusable."""
    from runtime_contracts.protocol.interaction import Channel, Direction, InteractionEvent, Modality   # noqa: PLC0415
    try:
        d = json.loads(bytes(event.body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise BadEvent("not json") from None
    if not isinstance(d, dict):
        raise BadEvent("not an object")
    kind = str(d.get("event") or "")
    if kind != "message_created":
        return "ignored", {"event": kind or "unknown"}
    conv, acct, inbox = d.get("conversation"), d.get("account"), d.get("inbox")
    if not (isinstance(conv, dict) and isinstance(acct, dict) and isinstance(inbox, dict)):
        raise BadEvent("a message_created event carries account, inbox and conversation")
    account, cid, mid, inbox_id = _int(acct, "id"), _int(conv, "id"), _int(d, "id"), _int(inbox, "id")
    channel = CHANNEL_OF.get(str(conv.get("channel") or ""))
    mt = d.get("message_type")
    outgoing = mt in (1, "outgoing", "template") or d.get("private") is True or mt in (2, "activity", 3)
    private = bool(d.get("private"))
    sender = d.get("sender") if isinstance(d.get("sender"), dict) else {}
    meta_sender = ((conv.get("meta") or {}).get("sender")) if isinstance(conv.get("meta"), dict) else None
    contact = meta_sender if isinstance(meta_sender, dict) else (sender if sender.get("type") == "contact" else {})
    source_id = str(((conv.get("contact_inbox") or {}).get("source_id")) or d.get("source_id") or "")
    attrs = d.get("content_attributes") if isinstance(d.get("content_attributes"), dict) else {}
    ours = str(attrs.get("aos_token") or "").startswith("aos-") or str(d.get("echo_id") or "").startswith("aos-")
    created = _epoch(d.get("created_at"))
    text = str(d.get("content") or "")[:8000]
    direction = "outbound" if outgoing else "inbound"
    if not outgoing and sender.get("type") not in ("contact", None):
        direction = "outbound"                                                # an agent's or a bot's message is never the customer's
    if channel is None:
        raise BadEvent(f"unsupported inbox channel {conv.get('channel')!r}")
    pts, _ = contact_points(channel, email=str(contact.get("email") or ""), phone=str(contact.get("phone_number") or ""), source_id=source_id, identifier=str(contact.get("identifier") or ""))
    subject = subject_of(pts, channel)
    ie = InteractionEvent(
        interaction_id=f"chatwoot:{account}:{mid}", conversation_id=f"chatwoot:{account}/{cid}", channel=Channel(channel), modality=Modality.TEXT,
        participant_ref=pts[0].key if pts else f"chatwoot:contact:{account}:{contact.get('id', '')}", text=text if direction == "inbound" or not private else "",
        timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created)), provenance="chatwoot",
        tenant=tenant, direction=Direction(direction), sender_ref=(pts[0].key if (pts and direction == "inbound") else f"chatwoot:user:{sender.get('id', '')}"),
        recipient_refs=(f"chatwoot:inbox:{inbox_id}",) if direction == "inbound" else ((pts[0].key,) if pts else ()),
        evidence_refs=(f"inbox:{getattr(event, 'event_id', '')}",), received_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time())))
    return "message", Inbound(tenant, account, cid, mid, inbox_id, channel, direction, private, ours, text, created, str(contact.get("name") or ""), str(contact.get("email") or ""),
                              str(contact.get("phone_number") or ""), str(contact.get("identifier") or ""), source_id,
                              str(contact.get("id") or ""), str(getattr(event, "event_id", "")), ie)


# ═══ the ledger ═════════════════════════════════════════════════════════════════════════════════════
_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(
  tenant TEXT NOT NULL, ref TEXT NOT NULL, account INTEGER NOT NULL, conversation_id INTEGER NOT NULL, inbox_id INTEGER NOT NULL, channel TEXT NOT NULL, binding_id TEXT NOT NULL,
  subject TEXT NOT NULL, name TEXT NOT NULL, points TEXT NOT NULL, entity_id TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'open',
  first_seen REAL NOT NULL, last_inbound_at REAL, last_inbound_msg INTEGER, last_agent_at REAL, last_text TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
  PRIMARY KEY(tenant, ref));
CREATE TABLE IF NOT EXISTS messages(
  tenant TEXT NOT NULL, account INTEGER NOT NULL, message_id INTEGER NOT NULL, ref TEXT NOT NULL, direction TEXT NOT NULL, private INTEGER NOT NULL, ours INTEGER NOT NULL,
  text TEXT NOT NULL, created_at REAL NOT NULL, event_id TEXT NOT NULL, interaction_hash TEXT NOT NULL, recorded REAL NOT NULL, PRIMARY KEY(tenant, account, message_id));
CREATE TABLE IF NOT EXISTS plans(
  id TEXT PRIMARY KEY, tenant TEXT NOT NULL, ref TEXT NOT NULL, inbound_msg INTEGER NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, code TEXT NOT NULL DEFAULT '',
  draft TEXT NOT NULL, note_args TEXT NOT NULL, reply_args TEXT NOT NULL DEFAULT '', assign_args TEXT NOT NULL DEFAULT '', note_ref TEXT NOT NULL DEFAULT '',
  proposal TEXT NOT NULL DEFAULT '{}', not_before REAL NOT NULL, receipt TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS plans_conv ON plans(tenant, ref, created);
CREATE TABLE IF NOT EXISTS timeline(seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, ref TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS routes(tenant TEXT NOT NULL, role TEXT NOT NULL, binding_id TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(tenant, role));
CREATE TABLE IF NOT EXISTS route_log(seq INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, role TEXT NOT NULL, binding_id TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL);
"""
TERMINAL = ("sent", "refused", "failed", "rejected", "superseded", "canceled", "handled_by_person", "outcome_unknown", "escalated")


class ConversationStore:
    """The workflow's own ledger: the conversations a verified webhook delivered, the messages, the plans (a draft and the reply it leads to), the timeline a screen shows, and the routes."""

    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _SCHEMA, what="W2 ledger")

    def close(self) -> None:
        self._db.close()

    # routes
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

    # conversations and messages
    def upsert_conversation(self, m: Inbound, *, binding_id: str, subject: str, points: Sequence[str]) -> dict:
        """Insert-or-update; ``last_inbound_at`` only moves forward (a delivery that arrives late never pulls the window back)."""
        now = self.clock()
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM conversations WHERE tenant=? AND ref=?", (m.tenant, m.ref)).fetchone()
            if r is None:
                c.execute("INSERT INTO conversations(tenant,ref,account,conversation_id,inbox_id,channel,binding_id,subject,name,points,first_seen,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                          (m.tenant, m.ref, m.account, m.conversation_id, m.inbox_id, m.channel, binding_id, subject, m.name, json.dumps(list(points)), now, now))
            else:
                if not r["subject"] and subject:                     # the contact gave an address later: learned once, never rewritten
                    c.execute("UPDATE conversations SET subject=?, points=?, updated=? WHERE tenant=? AND ref=?", (subject, json.dumps(list(points)), now, m.tenant, m.ref))
                if not r["binding_id"] and binding_id:               # first seen before a connection was chosen: it belongs to the first one chosen, and never moves after
                    c.execute("UPDATE conversations SET binding_id=? WHERE tenant=? AND ref=?", (binding_id, m.tenant, m.ref))
            if m.direction == "inbound" and not m.private:
                c.execute("UPDATE conversations SET last_inbound_at=?, last_inbound_msg=?, last_text=?, updated=? WHERE tenant=? AND ref=? AND (last_inbound_at IS NULL OR ?>=last_inbound_at)",
                          (m.created_at, m.message_id, m.text[:500], now, m.tenant, m.ref, m.created_at))
            elif not m.private and not m.ours:
                c.execute("UPDATE conversations SET last_agent_at=MAX(COALESCE(last_agent_at,0),?), updated=? WHERE tenant=? AND ref=?", (m.created_at, now, m.tenant, m.ref))
            return self._conv(c.execute("SELECT * FROM conversations WHERE tenant=? AND ref=?", (m.tenant, m.ref)).fetchone())

    @staticmethod
    def _conv(r) -> dict:
        d = dict(r)
        d["points"] = json.loads(d["points"] or "[]")
        return d

    def conversation(self, tenant: str, ref: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM conversations WHERE tenant=? AND ref=?", (tenant, ref)).fetchone()
        return self._conv(r) if r else None

    def conversations(self, tenant: str) -> List[dict]:
        with self._db.tx() as c:
            return [self._conv(r) for r in c.execute("SELECT * FROM conversations WHERE tenant=? ORDER BY updated DESC, ref", (tenant,))]

    def set_conversation(self, tenant: str, ref: str, **kw: Any) -> None:
        with self._db.tx() as c:
            c.execute(f"UPDATE conversations SET {', '.join(k + '=?' for k in kw)}, updated=? WHERE tenant=? AND ref=?", (*kw.values(), self.clock(), tenant, ref))

    def has_subject(self, tenant: str, subject: str, channel: str) -> bool:
        with self._db.tx() as c:
            r = c.execute("SELECT 1 FROM conversations WHERE tenant=? AND subject=? AND channel=? AND state!='opted_out' LIMIT 1", (tenant, subject, channel)).fetchone()
        return r is not None

    def add_message(self, m: Inbound) -> bool:
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO messages(tenant,account,message_id,ref,direction,private,ours,text,created_at,event_id,interaction_hash,recorded) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (m.tenant, m.account, m.message_id, m.ref, m.direction, int(m.private), int(m.ours), m.text, m.created_at, m.event_id, m.interaction.content_hash, self.clock()))
            return cur.rowcount == 1

    def messages(self, tenant: str, ref: str) -> List[dict]:
        with self._db.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM messages WHERE tenant=? AND ref=? ORDER BY created_at, message_id", (tenant, ref))]

    # plans
    def add_plan(self, pid: str, tenant: str, ref: str, inbound_msg: int, kind: str, draft: Mapping[str, Any], note_args: Mapping[str, Any], reply_args: Mapping[str, Any],
                 assign_args: Mapping[str, Any], proposal: Mapping[str, Any], not_before: float) -> bool:
        with self._db.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO plans(id,tenant,ref,inbound_msg,kind,state,draft,note_args,reply_args,assign_args,proposal,not_before,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (pid, tenant, ref, inbound_msg, kind, "new", json.dumps(dict(draft), sort_keys=True, default=str), json.dumps(dict(note_args), sort_keys=True),
                             json.dumps(dict(reply_args), sort_keys=True) if reply_args else "", json.dumps(dict(assign_args), sort_keys=True) if assign_args else "",
                             json.dumps(dict(proposal), sort_keys=True, default=str), not_before, self.clock()))
            return cur.rowcount == 1

    @staticmethod
    def _plan(r) -> dict:
        d = dict(r)
        for k in ("draft", "note_args", "reply_args", "assign_args", "proposal", "receipt"):
            d[k] = json.loads(d[k]) if d[k] else None
        return d

    def plan(self, pid: str) -> Optional[dict]:
        with self._db.tx() as c:
            r = c.execute("SELECT * FROM plans WHERE id=?", (pid,)).fetchone()
        return self._plan(r) if r else None

    def plan_by_effect(self, tenant: str, effect_id: str) -> Optional[dict]:
        for p in self.plans(tenant):
            for a in (p["note_args"], p["reply_args"], p["assign_args"]):
                if a and effect_id_for(tenant, str(a["binding_id"]), str(a["idempotency_key"])) == effect_id:
                    return p
        return None

    def plans(self, tenant: str, *, ref: str = "", state: str = "") -> List[dict]:
        q, a = "SELECT * FROM plans WHERE tenant=?", [tenant]
        if ref:
            q, a = q + " AND ref=?", a + [ref]
        if state:
            q, a = q + " AND state=?", a + [state]
        with self._db.tx() as c:
            return [self._plan(r) for r in c.execute(q + " ORDER BY created, id", a)]

    def update_plan(self, pid: str, **kw: Any) -> None:
        cols = {k: (json.dumps(v, sort_keys=True, default=str) if k in ("receipt", "draft", "reply_args", "note_args", "assign_args") and v is not None else v) for k, v in kw.items()}
        with self._db.tx() as c:
            c.execute(f"UPDATE plans SET {', '.join(k + '=?' for k in cols)} WHERE id=?", (*cols.values(), pid))

    # timeline
    def note(self, tenant: str, ref: str, kind: str, **detail: Any) -> None:
        with self._db.tx() as c:
            c.execute("INSERT INTO timeline(tenant,ref,kind,detail,at) VALUES(?,?,?,?,?)", (tenant, ref, kind, json.dumps(detail, sort_keys=True, default=str), self.clock()))

    def timeline(self, tenant: str, ref: str = "") -> List[dict]:
        with self._db.tx() as c:
            q, a = ("SELECT * FROM timeline WHERE tenant=? AND ref=? ORDER BY seq", (tenant, ref)) if ref else ("SELECT * FROM timeline WHERE tenant=? ORDER BY seq", (tenant,))
            return [{"seq": r["seq"], "ref": r["ref"], "kind": r["kind"], "detail": json.loads(r["detail"]), "at": r["at"]} for r in c.execute(q, a)]


# ═══ what the boundary enforces for a conversation ══════════════════════════════════════════════════
class ConversationRules:
    """Installed on the guard (``OutboundGuard(rules=[rules], inbound_oracle=rules.oracle)``). It can only refuse; consent, provider policy and authority are checked independently."""

    SEND, NOTE = "chat.message.send", "support.note.create"
    governs_conversations = True            # the guard refuses an effect inside a conversation unless a rule like this one is installed (``OutboundGuard.rule_refusal``)

    def __init__(self, store: ConversationStore) -> None:
        self.store = store

    def _conv(self, effect: Effect) -> Optional[dict]:
        ref = str(effect.payload.get("conversation_ref") or "")
        return self.store.conversation(effect.tenant, ref) if ref else None

    def oracle(self, effect: Effect) -> Optional[Tuple[Optional[float]]]:
        if effect.provider != "chatwoot" or not effect.payload.get("conversation_ref"):
            return None
        c = self._conv(effect)
        return (c["last_inbound_at"] if c else None,)

    def __call__(self, effect: Effect, binding: Any, execution: bool) -> Optional[GuardDecision]:
        if effect.provider != "chatwoot" or not effect.operation.startswith(("chat.", "support.")):
            return None
        no = lambda code, why: GuardDecision(False, code, why)             # noqa: E731
        ref = str(effect.payload.get("conversation_ref") or "")
        conv = self.store.conversation(effect.tenant, ref) if ref else None
        if conv is None:
            return no("conversation_unknown", "this is not a conversation a verified delivery from your inbox created")
        if conv["binding_id"] != effect.binding_id:
            return no("conversation_binding_mismatch", "the conversation belongs to another connection")
        if effect.operation != self.SEND:
            return None
        if effect.subject != conv["subject"] or effect.channel != conv["channel"]:
            return no("conversation_subject_mismatch", "the recipient is not this conversation's contact on this channel")
        if effect.channel == "whatsapp" and WHATSAPP_PRODUCTION_GATED and binding is not None and binding.environment.value == "production":
            return no("whatsapp_production_gated", "automated WhatsApp replies in production are not enabled: a person answers in the inbox (legal and provider-terms review pending)")
        text = str(effect.payload.get("text") or "")
        if PLACEHOLDER.search(text):
            return no("placeholder_unresolved", "the message still holds a placeholder that nothing filled in")
        if effect.template_class == "human_agent":
            if effect.channel not in ("messenger", "instagram"):
                return no("unknown_template_class", "the Human Agent tag exists on Messenger and Instagram only")
            if effect.payload.get("human_authored") is not True or effect.grant_id:
                return no("human_agent_manual_only", "the Human Agent tag is for a reply a person wrote and approved; no standing policy and no automated draft may use it")
        if effect.channel == "email" and effect.purpose not in SERVICE_PURPOSES and not UNSUBSCRIBE_RE.search(text):
            return no("unsubscribe_missing", "a non-service email must tell the person how to unsubscribe")
        return None


class ConversationDirectory:
    """The standing authorizer's ``RecipientDirectory`` for ``support_contacts``: someone who wrote to the inbox (a verified delivery) and has not opted out."""

    def __init__(self, store: ConversationStore, channel_of: Callable[[str], str] = lambda s: "") -> None:
        self.store = store

    def member(self, tenant: str, subject: str, selector: str) -> bool:
        if selector not in ("support_contacts", "inbound_leads"):
            return False
        with self.store._db.tx() as c:
            return c.execute("SELECT 1 FROM conversations WHERE tenant=? AND subject=? AND state!='opted_out' LIMIT 1", (tenant, subject)).fetchone() is not None


# ═══ the worker ═════════════════════════════════════════════════════════════════════════════════════
@dataclass
class W2Config:
    tenant: str
    #: a standing policy a routine reply may run under ("" = every reply waits for a person); a terms grant for private notes and assignments ("" = each waits for a person)
    standing_policy_id: str = ""
    note_grant_id: str = ""
    assign_grant_id: str = ""
    worker_subject: str = "worker:w2"
    #: the purposes a customer's own message is evidence of consent for (a person who wrote to you first, for answering that message). Never marketing.
    inbound_purposes: Tuple[str, ...] = ("support",)
    #: the owner's name (as ``escalate.rules`` writes it) -> the inbox's agent id
    owners: Mapping[str, int] = field(default_factory=dict)
    info_requests: Tuple[InfoRequest, ...] = ()
    #: what a reply costs on a channel, in minor units, as the OWNER states it (a metered channel's price is not carried by the policy table: an undeclared price is shown as unknown
    #: on the card and no standing policy covers the reply)
    declared_costs: Mapping[str, int] = field(default_factory=dict)


class InboxWorker:
    def __init__(self, *, config: W2Config, store: ConversationStore, call: GatewayCaller, identity: Any, consent: Any, context: Callable[..., Any],
                 clock: Callable[[], float] = time.time, drafter: Optional[ModelDrafter] = None, approvals: Any = None,
                 environment_of: Callable[[str], str] = lambda binding_id: "sandbox") -> None:
        self.cfg, self.store, self.call, self.identity, self.consent, self.context = config, store, call, identity, consent, context
        self.clock, self.drafter, self.approvals = clock, drafter, approvals
        #: ``environment_of(binding_id)`` -> ``sandbox`` | ``production`` (read from the connection; the boundary refuses WhatsApp in production independently of this)
        self.environment_of = environment_of

    # ── the webhook-triggered entry point ────────────────────────────────────────────────────────────
    def run_once(self, inbox: DurableEventInbox, worker: str = "w2-worker", limit: int = 100) -> Dict[str, int]:
        return inbox.process(self.handle, worker, limit=limit)

    def handle(self, claim: ClaimedEvent) -> None:
        kind, m = parse_event(claim.event, tenant=self.cfg.tenant)
        if kind == "ignored":
            return
        self.process(m)

    def _binding(self) -> str:
        return self.store.route(self.cfg.tenant, "chat.inbox")

    def process(self, m: Inbound) -> Optional[dict]:
        """Everything done for one message. Re-runnable: a redelivery after a crash repeats only what is not already recorded (the message row is written first, the steps are idempotent)."""
        t = self.cfg.tenant
        bid = self._binding()
        pts, rejected = contact_points(m.channel, email=m.email, phone=m.phone, source_id=m.source_id, identifier=m.identifier)
        subject = subject_of(pts, m.channel)
        self.store.add_message(m)
        conv = self.store.upsert_conversation(m, binding_id=bid, subject=subject, points=[p.key for p in pts])
        if not bid:
            self.store.note(t, m.ref, "inbox_not_routed", message=m.message_id)
            return None
        if m.direction == "outbound":
            return self._outbound_seen(m, conv)
        # 1. an opt-out is written before ANYTHING else: before identity, before a consent grant, before any draft exists
        sig = opt_out_signal(m.text, m.channel)
        if sig in ("exact", "phrase"):
            return self._opt_out(m, conv, sig)
        if sig == "resume":
            self.store.note(t, m.ref, "resume_requested", message=m.message_id)
            return self._escalate_to_person(m, conv, reason="the customer asks to receive messages again; lifting an opt-out needs a person and evidence", rule="resume")
        # 2. identity, by contact-point key; an ambiguous contact is parked and never merged
        if pts or m.channel:
            obs = self.identity.observe(t, points=pts, bindings=([("chatwoot", f"{m.account}:contact:{m.contact_id}")] if m.contact_id else []), name=m.name, evidence_ref=f"chatwoot:{m.ref}:{m.message_id}",
                                        actor="w2", rejected=rejected)
            if obs.state in ("parked", "conflict"):
                self.store.set_conversation(t, m.ref, state="identity_parked")
                self.store.note(t, m.ref, "identity_parked", state=obs.state, item=obs.parked_item, ladder=obs.ladder)
            else:
                self.store.set_conversation(t, m.ref, entity_id=obs.entity_id or "")
                self.store.note(t, m.ref, "message_received", message=m.message_id, channel=m.channel, identity=obs.state, rejected=list(obs.rejected))
        # 3. only the newest customer message is answered (a delivery that arrives late is recorded, not answered over the newer one)
        conv = self.store.conversation(t, m.ref)
        if conv["last_inbound_msg"] != m.message_id:
            self.store.note(t, m.ref, "older_message_not_answered", message=m.message_id, newest=conv["last_inbound_msg"])
            return None
        if not subject:
            self.store.note(t, m.ref, "no_contact_point", channel=m.channel)
            return self._escalate_to_person(m, conv, reason="no address for this contact on this channel: the product cannot reply", rule="no_contact_point")
        if self.consent.is_suppressed(t, [subject], m.channel):
            return self._escalate_to_person(m, conv, reason="this contact asked not to be contacted: whether to answer them is a person's decision", rule="suppressed_contact")
        self._supersede_open_plans(m, "newer_message")
        # 4. the person's own escalation rules
        res = self.context("operations.support_escalation")
        route = self._route_escalation(res, m)
        if route is not None:
            return self._escalate(m, conv, route, res)
        # 5. WhatsApp in production is human-only
        if m.channel == "whatsapp" and self._env(bid) == "production":
            return self._escalate_to_person(m, conv, reason="automated WhatsApp replies in production are not enabled; a person answers", rule="whatsapp_production_gated")
        return self._plan_reply(m, conv, res)

    # ── helpers ──────────────────────────────────────────────────────────────────────────────────────
    def _env(self, binding_id: str) -> str:
        return self.environment_of(binding_id)

    def _outbound_seen(self, m: Inbound, conv: dict) -> Optional[dict]:
        t = self.cfg.tenant
        if m.ours or m.private:
            return None                                                      # our own message coming back, or a note: nothing to do (a note never triggers a draft)
        if any(p["state"] == "sent" and (p["reply_args"] or {}).get("body") == m.text for p in self.store.plans(t, ref=m.ref)):
            return None                                                      # our own reply echoed back by an inbox that does not return the marker
        self.store.note(t, m.ref, "person_replied", message=m.message_id)
        n = 0
        for p in self.store.plans(t, ref=m.ref):
            if p["state"] not in TERMINAL and p["kind"] == "reply":
                self._cancel_plan(p, "handled_by_person", "a person answered in the inbox")
                n += 1
        return {"superseded": n}

    def _route_escalation(self, res: Any, m: Inbound) -> Optional[Mapping[str, Any]]:
        from .proposals import route_escalation   # noqa: PLC0415
        fields = {"text": m.text.casefold(), "channel": m.channel, "inbox": str(m.inbox_id), "attachments": 0, "message_length": len(m.text)}
        out = route_escalation(res, fields)
        if out["needs_review"]:
            self.store.note(self.cfg.tenant, m.ref, "escalation_rules_invalid", entries=[e.get("entry_id") for e in out["invalid_entries"]])
        return {**out["routes"][0], "provenance": out["provenance"]} if out["escalate"] else None

    def _opt_out(self, m: Inbound, conv: dict, sig: str) -> dict:
        """The customer said STOP. Recorded first: the suppression, the revoked consent, the cancelled plans. Only then does anything else happen, and nothing is drafted."""
        t, subject = self.cfg.tenant, conv["subject"]
        ev = f"chatwoot:{m.ref}:{m.message_id}"
        if subject:
            self.consent.suppress(t, subject, m.channel, reason="the customer asked to stop", source="inbound_stop", evidence_ref=ev, at=m.created_at if m.created_at > 0 else None)
            for rec in self.consent.history(t, subject):
                if rec.channel == m.channel and rec.state.value == "granted":
                    self.consent.revoke(t, subject, m.channel, rec.purpose, source="inbound_stop", evidence_ref=ev)
        self.store.set_conversation(t, m.ref, state="opted_out")
        n = 0
        for p in self.store.plans(t, ref=m.ref):
            if p["state"] not in TERMINAL:
                self._cancel_plan(p, "canceled", "the customer opted out")
                n += 1
        for other in self.store.conversations(t):                             # the same person's other conversations on this channel
            if subject and other["subject"] == subject and other["channel"] == m.channel and other["ref"] != m.ref:
                for p in self.store.plans(t, ref=other["ref"]):
                    if p["state"] not in TERMINAL:
                        self._cancel_plan(p, "canceled", "the customer opted out")
                        n += 1
        self.store.note(t, m.ref, "opted_out", message=m.message_id, signal=sig, subject_recorded=bool(subject), canceled=n)
        if sig == "phrase" or not subject:
            self._note_for_person(m, "Possible opt-out wording (\"%s\"). Messages to this contact on %s are stopped. If that was not meant, a person can lift it with evidence." % (m.text[:80], m.channel),
                                  key=f"w2-{m.ref.replace('/', '-')}-{m.message_id}-optout-note")
        return {"opted_out": True, "canceled": n}

    def _cancel_plan(self, p: dict, state: str, why: str) -> None:
        """Mark a plan ended and withdraw any approval still waiting for it: what a person approved earlier cannot be spent later."""
        t = self.cfg.tenant
        if self.approvals is not None:
            for a in (p["reply_args"], p["note_args"], p["assign_args"]):
                if a:
                    self.approvals.revoke_approval(t, effect_id_for(t, str(a["binding_id"]), str(a["idempotency_key"])), actor="w2", reason=why)
        self.store.update_plan(p["id"], state=state, code=state)
        self.store.note(t, p["ref"], f"plan_{state}", plan=p["id"], why=why)

    def _supersede_open_plans(self, m: Inbound, why: str) -> None:
        for p in self.store.plans(self.cfg.tenant, ref=m.ref):
            if p["state"] not in TERMINAL and p["kind"] == "reply" and p["inbound_msg"] != m.message_id:
                self._cancel_plan(p, "superseded", why)

    def _note_for_person(self, m: Inbound, text: str, *, key: str, **extra: Any) -> Optional[dict]:
        bid = self._binding()
        args = dict(binding_id=bid, conversation_ref=m.ref, body=text, idempotency_key=key, **extra, **({"grant_id": self.cfg.note_grant_id} if self.cfg.note_grant_id else {}))
        kind, rc = _result(self.call("webhook", self.cfg.worker_subject, self.cfg.tenant, "support.note.create", args))
        self.store.note(self.cfg.tenant, m.ref, "note_for_person", result=kind, state=rc.get("state"), code=rc.get("code"))
        return rc

    # ── escalation ───────────────────────────────────────────────────────────────────────────────────
    def _escalate_to_person(self, m: Inbound, conv: dict, *, reason: str, rule: str) -> dict:
        pid = f"w2-{m.ref.replace('/', '-')}-{m.message_id}-human"
        route = {"rule": rule, "owner": "", "channel": "inbox", "entry_id": "", "reason": reason}
        return self._escalate(m, conv, route, None, plan_id=pid)

    def _escalate(self, m: Inbound, conv: dict, route: Mapping[str, Any], res: Any, *, plan_id: str = "") -> dict:
        t, bid = self.cfg.tenant, self._binding()
        pid = plan_id or f"w2-{m.ref.replace('/', '-')}-{m.message_id}-escalate"
        owner = str(route.get("owner") or "")
        reason = str(route.get("reason") or f"your rule {route.get('rule')} matched")
        key = pid
        note = dict(binding_id=bid, conversation_ref=m.ref, body=f"Needs a person. {reason}" + (f" Handed to {owner}." if owner else ""), idempotency_key=f"{key}-note",
                    **({"grant_id": self.cfg.note_grant_id} if self.cfg.note_grant_id else {}))
        assign = dict(binding_id=bid, conversation_ref=m.ref, assignee=owner, reason=reason[:300], idempotency_key=f"{key}-assign",
                      **({"grant_id": self.cfg.assign_grant_id} if self.cfg.assign_grant_id else {})) if owner else {}
        prov = (route.get("provenance") or {}) if isinstance(route, Mapping) else {}
        self.store.add_plan(pid, t, m.ref, m.message_id, "escalation", {"kind": "escalation", "rule": route.get("rule"), "owner": owner, "channel": route.get("channel"),
                                                                           "entry_id": route.get("entry_id"), "reason": reason}, note, {}, assign, {"provenance": prov}, self.clock())
        self.store.note(t, m.ref, "escalated", rule=route.get("rule"), owner=owner or None, via=route.get("channel"), entry=route.get("entry_id") or None, reason=reason)
        return self.advance_plan(pid) or {}

    # ── a reply ──────────────────────────────────────────────────────────────────────────────────────
    def _plan_reply(self, m: Inbound, conv: dict, res: Any) -> Optional[dict]:
        t, bid = self.cfg.tenant, self._binding()
        draft: Optional[Draft] = None
        why_not_model = ""
        if self.drafter is not None:
            draft, why_not_model = self.drafter.draft(res, name=conv["name"], text=m.text, channel=m.channel)
        if draft is None:
            draft = draft_reply(res, name=conv["name"], text=m.text, info_requests=self.cfg.info_requests, channel=m.channel)
            if why_not_model and not why_not_model.startswith("model_not_authorized"):
                draft.notes.append(why_not_model)
        pid = f"w2-{m.ref.replace('/', '-')}-{m.message_id}-reply"
        routine = bool(draft.message_class) and draft.sendable_as_written
        grant = self.cfg.standing_policy_id if routine else ""
        prefix = "Draft reply (private note: the customer does not see this). " + draft.label() + "\n\n"
        note = dict(binding_id=bid, conversation_ref=m.ref, body=prefix + draft.text, idempotency_key=f"{pid}-note", draft_for=pid, provenance=draft.provenance_class,
                    **({"grant_id": self.cfg.note_grant_id} if self.cfg.note_grant_id else {}))
        reply = dict(binding_id=bid, conversation_ref=m.ref, subject=conv["subject"], channel=m.channel, purpose=draft.purpose, body=draft.text, idempotency_key=pid,
                     **({"message_class": draft.message_class} if draft.message_class else {}), **({"grant_id": grant} if grant else {}),
                     **({"cost_minor": int(self.cfg.declared_costs[m.channel])} if m.channel in self.cfg.declared_costs else {}))
        proposal = {"kind": draft.kind, "provenance_class": draft.provenance_class, "label": draft.label(), "notes": draft.notes, "placeholders": list(draft.placeholders),
                    "language": draft.language, "context": draft.context, "standing_eligible": routine, "customer_message": m.text[:500], "message_id": m.message_id}
        self.consent_for(m, conv, draft.purpose)
        if self.store.add_plan(pid, t, m.ref, m.message_id, "reply", {"kind": draft.kind, "text": draft.text, "message_class": draft.message_class, "purpose": draft.purpose}, note, reply, {},
                               proposal, self.clock()):
            self.store.note(t, m.ref, "draft_made", plan=pid, draft_kind=draft.kind, provenance=draft.provenance_class, standing=bool(grant), placeholders=list(draft.placeholders),
                            notes=draft.notes, entries=[e.get("entry_id") for e in (draft.context.get("provenance") or {}).get("entries", [])])
        return self.advance_plan(pid)

    def consent_for(self, m: Inbound, conv: dict, purpose: str) -> None:
        """Recorded once, with the message as its evidence: the customer wrote first, so a reply to THAT message for this purpose is agreed. It is a record, not an assumption, and a
        suppression written earlier still wins (the check refuses before it reads consent)."""
        t, subject = self.cfg.tenant, conv["subject"]
        if purpose not in set(self.cfg.inbound_purposes) | ({"appointment"} if purpose == "appointment" else set()):
            return
        if self.consent.is_suppressed(t, [subject], m.channel):
            return
        if not self.consent.check(t, subject, m.channel, purpose, binding_id=conv["binding_id"]).allowed:
            self.consent.grant(t, subject, m.channel, purpose, source="inbound_message", evidence_ref=f"chatwoot:{m.ref}:{m.message_id}", captured_via=conv["binding_id"])

    # ── the step machine (idempotent: safe after an approval, a restart or a retry) ──────────────────────
    def advance_plan(self, pid: str, *, protocol: str = "webhook") -> Optional[dict]:
        t = self.cfg.tenant
        p = self.store.plan(pid)
        if p is None:
            raise KeyError(pid)
        if p["state"] in TERMINAL:
            return p
        # the connection the workflow uses now: a plan made for another one is dropped, never sent through the old one
        if p["note_args"]["binding_id"] != self._binding():
            self.store.update_plan(pid, state="superseded", code="route_changed")
            self.store.note(t, p["ref"], "plan_superseded", plan=pid, why="route_changed")
            return self.store.plan(pid)
        if p["state"] in ("new", "note_awaiting_approval", "note_unknown"):
            # a note whose outcome was not known is asked about again here: the boundary never resends it (its outbox row is not pending), it only reports what a reconcile found
            kind, rc = _result(self.call(protocol, self.cfg.worker_subject, t, "support.note.create", p["note_args"]))
            if kind == "pending":
                if p["state"] != "note_awaiting_approval":                    # said once, when it starts waiting: a pass that finds it still waiting adds nothing
                    self.store.update_plan(pid, state="note_awaiting_approval")
                    self.store.note(t, p["ref"], "note_awaiting_approval", plan=pid)
                return self.store.plan(pid)
            if not (kind == "done" and rc.get("executed")):
                code = rc.get("code") or rc.get("state") or "error"
                state = "note_unknown" if rc.get("state") == "unknown_outcome" else "failed"
                self.store.update_plan(pid, state=state, code=str(code), receipt=rc)
                if p["state"] != state:
                    self.store.note(t, p["ref"], "note_not_written", plan=pid, code=code)
                return self.store.plan(pid)
            self.store.update_plan(pid, state="drafted", note_ref=str(rc.get("provider_ref") or ""))
            self.store.note(t, p["ref"], "draft_note_written", plan=pid, receipt=_brief(rc))
            p = self.store.plan(pid)
        if p["kind"] == "escalation":
            return self._finish_escalation(p, protocol)
        if p["state"] in ("drafted", "awaiting_approval"):
            if not p["reply_args"]["subject"]:
                return p
            if p["not_before"] <= self.clock():
                return self.dispatch(pid, protocol=protocol)
        return self.store.plan(pid)

    def _finish_escalation(self, p: dict, protocol: str) -> dict:
        t = self.cfg.tenant
        if p["assign_args"]:
            kind, rc = _result(self.call(protocol, self.cfg.worker_subject, t, "support.conversation.assign", p["assign_args"]))
            if kind == "pending":
                if p["state"] != "assign_awaiting_approval":
                    self.store.update_plan(p["id"], state="assign_awaiting_approval")
                    self.store.note(t, p["ref"], "assign_awaiting_approval", plan=p["id"], owner=p["assign_args"]["assignee"])
                return self.store.plan(p["id"])
            ok = kind == "done" and rc.get("executed")
            self.store.note(t, p["ref"], "assigned" if ok else "assign_not_done", plan=p["id"], owner=p["assign_args"]["assignee"], code=rc.get("code"), receipt=_brief(rc))
            self.store.update_plan(p["id"], state="escalated" if ok else "failed", code=str(rc.get("code") or ""), receipt=rc)
        else:
            self.store.update_plan(p["id"], state="escalated", code="no_owner")
        return self.store.plan(p["id"])

    def dispatch(self, pid: str, *, protocol: str) -> dict:
        """Send (or park for approval) the reply through the gateway. The route is read again first, and the conversation must still be open to a reply."""
        t = self.cfg.tenant
        p = self.store.plan(pid)
        if p["reply_args"]["binding_id"] != self._binding():
            self.store.update_plan(pid, state="superseded", code="route_changed")
            self.store.note(t, p["ref"], "plan_superseded", plan=pid, why="route_changed")
            return self.store.plan(pid)
        kind, rc = _result(self.call(protocol, self.cfg.worker_subject, t, "comms.send", p["reply_args"]))
        if kind == "done" and rc.get("state") == "refused" and str(rc.get("code") or "").startswith("standing_") and p["reply_args"].get("grant_id"):
            # the standing policy does not cover THIS reply (an unknown price, a quiet hour, a class it does not list): a person decides it instead, under a new key (another authority is another effect)
            self.store.note(t, p["ref"], "standing_not_covering", plan=pid, code=rc.get("code"))
            args = {k: v for k, v in p["reply_args"].items() if k != "grant_id"}
            args["idempotency_key"] = f"{pid}-p"
            self.store.update_plan(pid, reply_args=args)
            kind, rc = _result(self.call(protocol, self.cfg.worker_subject, t, "comms.send", args))
        return self._record_reply(pid, kind, rc)

    def _record_reply(self, pid: str, kind: str, rc: Dict[str, Any]) -> dict:
        t = self.cfg.tenant
        p = self.store.plan(pid)
        if kind == "pending":
            if p["state"] != "awaiting_approval":
                self.store.update_plan(pid, state="awaiting_approval")
                self.store.note(t, p["ref"], "reply_awaiting_approval", plan=pid)
        elif kind == "done":
            state = {"sent": "sent", "confirmed": "sent", "unknown_outcome": "outcome_unknown", "refused": "refused", "failed": "failed"}.get(rc.get("state"), "failed")
            if rc.get("code") in ("approval_rejected", "approval_revoked") and state == "refused":
                state = "rejected"
            self.store.update_plan(pid, state=state, code=str(rc.get("code") or ""), receipt=rc)
            self.store.note(t, p["ref"], f"reply_{state}", plan=pid, code=rc.get("code"), receipt=_brief(rc))
            if state == "sent":
                self.store.set_conversation(t, p["ref"], last_agent_at=self.clock())
        else:
            self.store.update_plan(pid, state="failed", code=str(rc.get("code") or "error"))
            self.store.note(t, p["ref"], "reply_failed", plan=pid, code=rc.get("code"))
        return self.store.plan(pid)


# ═══ the scheduled entry point ══════════════════════════════════════════════════════════════════════
class ReplyQueue:
    """Dispatches replies that were planned for later, and gives a plan whose note waited for a person another turn. Each is a fresh gateway call at the moment it is run:
    consent, the window, the grant, the approval, the connection and the kill switch are read then, not when the draft was made."""

    def __init__(self, worker: InboxWorker) -> None:
        self.worker = worker

    def tick(self, now: Optional[float] = None) -> List[dict]:
        out = []
        for p in self.worker.store.plans(self.worker.cfg.tenant):
            if p["state"] in ("drafted", "awaiting_approval") and p["kind"] == "reply" and p["not_before"] <= (self.worker.clock() if now is None else now):
                out.append(self.worker.dispatch(p["id"], protocol="scheduler"))
            elif p["state"] in ("new", "note_awaiting_approval", "note_unknown", "assign_awaiting_approval"):
                out.append(self.worker.advance_plan(p["id"], protocol="scheduler"))
        return [x for x in out if x]


# ═══ the Sidekick entry point ═══════════════════════════════════════════════════════════════════════
class SidekickReply:
    """What Sidekick shows and what applying it does. ``apply`` is called only from a route that needs the person's own session: it records the person's approval of exactly
    that reply and then sends it as an ordinary gateway call. A note, an assignment and a status change are approved the same way (``approve_effect``)."""

    def __init__(self, worker: InboxWorker, boundary: Any) -> None:
        self.worker, self.boundary = worker, boundary

    def proposals(self) -> List[dict]:
        t, out = self.worker.cfg.tenant, []
        for p in self.worker.store.plans(t, state="awaiting_approval"):
            if p["kind"] != "reply":
                continue
            eid = effect_id_for(t, str(p["reply_args"]["binding_id"]), str(p["reply_args"]["idempotency_key"]))
            row = self.boundary.approvals.get(t, eid)
            conv = self.worker.store.conversation(t, p["ref"])
            out.append({"plan_id": p["id"], "effect_id": eid, "conversation": p["ref"], "channel": conv["channel"], "to": conv["name"] or conv["subject"], "message": p["reply_args"]["body"],
                        "message_class": p["reply_args"].get("message_class"), "card": json.loads(row["card"]) if row else {}, "draft": p["draft"], "proposal": p["proposal"]})
        return out

    def apply(self, effect_id: str, *, person: str, note: str = "") -> dict:
        t = self.worker.cfg.tenant
        p = self.worker.store.plan_by_effect(t, effect_id)
        if p is None:
            raise KeyError(effect_id)
        self.boundary.approve(t, effect_id, approver=person, note=note)
        if p["reply_args"] and effect_id == effect_id_for(t, str(p["reply_args"]["binding_id"]), str(p["reply_args"]["idempotency_key"])):
            kind, rc = _result(self.worker.call("sidekick", f"sidekick:{person}", t, "comms.send", p["reply_args"]))
            self.worker._record_reply(p["id"], kind, rc)
            return rc
        self.worker.advance_plan(p["id"], protocol="sidekick")
        return {"state": "approved"}

    def reject(self, effect_id: str, *, person: str, note: str = "") -> dict:
        t = self.worker.cfg.tenant
        p = self.worker.store.plan_by_effect(t, effect_id)
        self.boundary.reject(t, effect_id, approver=person, note=note)
        if p is not None:
            self.worker.store.update_plan(p["id"], state="rejected", code="rejected_by_person")
            self.worker.store.note(t, p["ref"], "plan_rejected", plan=p["id"], by=person)
        return {"state": "rejected"}


# ═══ the mission entry point ════════════════════════════════════════════════════════════════════════
def mission_operator(call: GatewayCaller, tenant: str, subject: str = "mission:w2") -> Any:
    """An ``Operator`` a mission node can invoke: the support capabilities and ``comms.send`` become gateway calls labelled ``mission``."""
    from agentic_os.mission.operator_sdk import Operator, capability   # noqa: PLC0415
    names = ("comms.send", "support.note.create", "support.conversation.assign", "support.conversation.set_status")

    def make(name: str):
        def run(inputs: dict) -> dict:
            kind, rc = _result(call("mission", subject, tenant, name, dict(inputs)))
            return {"status": {"pending": "pending_approval", "done": "ok", "error": "error"}[kind], **rc}
        return run
    return Operator("w2", [capability(n, make(n), provides=[n], operator="w2") for n in names])
