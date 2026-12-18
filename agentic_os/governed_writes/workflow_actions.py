"""The writes the workflow templates (``agentic_os.workflows``) add to the governed writes, and the one that groups them.

Like every governed write these are proposed, shown to a person, approved on a digest of exactly what will be written, performed once
through the Mission Runtime's gate and read back in the application. They are served to no external agent (``served_by="workflows"``):
only a workflow run a person launched proposes them.

* ``support.request_outreach``: ONE outgoing message to a customer in a Chatwoot inbox (the contact and the conversation are found, or made
  if there are none). Before the message is sent, an internal note in the same conversation records the workflow's business key (a keyed MAC
  only this installation can make, ``workflows.spec.stage_key``): that note is the reservation. Before anything is written, every message of
  every conversation of the contact is read (page by page): a reservation followed by an outgoing message means it was already sent, and
  nothing is sent again; a reservation with no message after it means an earlier attempt did not finish, and nothing is sent until a person
  has looked (the outcome is unknown, so it is never repeated by itself).
* ``crm.request_note`` / ``crm.request_task``: a note or a task on a Twenty person, with the business key in its text; one with the same key
  already on the person is not written again.
* ``workflows.request_steps``: up to four of the writes above and of the existing internal ones (a private support note, an ERPNext
  comment, a DRAFT purchase order), approved together as ONE request, so a person approves "send this, and record that" once and sees both.
  Each step is checked against its own action's schema, reserved-text rule and the tenant's grant of its application when it is proposed and
  again when it is performed. They run in order; when one fails after an earlier one changed something, the rest are not attempted and the
  request ends ``executed_unverified`` with what happened, never "nothing was changed".
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping

from agentic_os.governed_writes.apps import NotApplied, OutcomeUnknown

#: the business key a workflow step writes into the application (``workflows.spec.stage_key``), so that a lost local record still cannot send
#: twice; the grouped request carries the stage and subject it was made for, and it is verified against them before anything is written
KEY = {"type": "string", "pattern": r"^wf-[0-9a-f]{16}$"}
#: what one conversation is read to, at most, when looking for a business key (Chatwoot returns 20 messages a page)
MAX_PAGES = 100
#: the installation setting (docs/WORKFLOW_TEMPLATES.md): ``on`` (the default), ``no-messages`` (nothing is sent to a customer) or ``off``
ENV_SETTING = "AGENTIC_OS_WORKFLOWS"
_UUID = r"^[0-9a-fA-F-]{8,64}$"
_DATE = r"^\d{4}-\d{2}-\d{2}$"
_TEMPLATE = r"^[a-z][a-z0-9_]{1,40}$"
#: what one workflow request may group, at most once each
BUNDLEABLE = ("support.request_outreach", "support.request_private_note", "crm.request_note", "crm.request_task", "erp.request_comment",
              "erp.request_draft_purchase_order")
MAX_STEPS = 4


def _schema(required: List[str], **properties: Any) -> Dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "properties": properties, "required": required}


def _text(maximum: int, **extra: Any) -> Dict[str, Any]:
    return {"type": "string", "minLength": 1, "maxLength": maximum, **extra}


def tag(key: str) -> str:
    return f"[{key}]"


def setting() -> str:
    """``on`` | ``no-messages`` | ``off``. Anything else is ``off``: a setting that cannot be read turns workflows off, never on."""
    import os  # noqa: PLC0415
    value = os.environ.get(ENV_SETTING, "").strip().lower() or "on"
    return value if value in ("on", "no-messages", "off") else "off"


def messages_allowed() -> bool:
    return setting() == "on"


# ── Chatwoot: one outgoing message ───────────────────────────────────────────────
def every_message(w: Any, conversation_id: int) -> List[dict]:
    """Every message of a conversation, oldest first. Chatwoot answers with the latest page and, given ``before``, the page before it; this
    reads back to the first message. More than ``MAX_PAGES`` pages is refused rather than half-read (``NotApplied``: nothing is written)."""
    out: Dict[int, dict] = {}
    before = None
    for _ in range(MAX_PAGES):
        page = w.messages(conversation_id) if before is None else w.messages(conversation_id, before=before)
        new = [m for m in page or [] if isinstance(m.get("id"), int) and m["id"] not in out]
        if not new:
            return [out[k] for k in sorted(out)]
        for m in new:
            out[m["id"]] = m
        before = min(m["id"] for m in new)
    raise NotApplied(f"conversation {conversation_id} has more messages than can be checked for the business key; nothing was written")


def _outgoing(m: Mapping[str, Any]) -> bool:
    return m.get("private") is False and m.get("message_type") in (1, "outgoing")


def _reservation(w: Any, contact_id: int, key: str) -> "tuple[int, int, int] | None":
    """(conversation, reservation note id, the outgoing message after it that IS the reserved one, or 0) of an earlier send under this
    business key, in any of the contact's conversations. The reserved message is the one whose text carries the mark the reservation
    recorded (``spec.text_mark``): another reply after it, by a person or an automation, is not it."""
    from agentic_os.workflows.spec import text_mark  # noqa: PLC0415
    for conv in w.contact_conversations(contact_id):
        cid = conv.get("id")
        if not isinstance(cid, int):
            continue
        msgs = every_message(w, cid)
        note = next((m for m in msgs if m.get("private") is True and tag(key) in str(m.get("content") or "")), None)
        if note is not None:
            said = str(note.get("content") or "")
            sent = next((m for m in msgs if _outgoing(m) and int(m["id"]) > int(note["id"])
                         and f"[{text_mark(str(m.get('content') or ''))}]" in said), None)
            return cid, int(note["id"]), int(sent["id"]) if sent else 0
    return None


def _outreach(w: Any, i: Mapping[str, Any], footer: str, rid: str) -> Any:
    from agentic_os.governed_writes.actions import Outcome, _read_back  # noqa: PLC0415
    if not messages_allowed():
        raise NotApplied(f"messages to customers are turned off on this installation ({ENV_SETTING}); nothing was sent")
    email, inbox, key = i["email"].strip(), int(i["inbox_id"]), i["key"]
    contacts = w.find_contacts(email)
    contact = contacts[0] if contacts else None
    if contact is not None:
        earlier = _reservation(w, int(contact["id"]), key)
        if earlier is not None and earlier[2]:
            return Outcome(False, True, f"conversation/{earlier[0]}/message/{earlier[2]}",
                           "the message reserved under this business key is in the conversation", "already sent under this business key; nothing was sent again")
        if earlier is not None:
            from agentic_os.governed_writes.apps import OutcomeUnknown as _Unknown  # noqa: PLC0415
            raise _Unknown(f"conversation {earlier[0]} holds this business key's reservation but not the reserved message after it: an earlier "
                           "attempt did not finish, and whether the customer got it cannot be told. Nothing was sent now; check the conversation")
    changed: List[str] = []

    def partial(step: str, e: Exception, sent: str = "nothing was sent to the customer") -> Any:
        why = str(e) if isinstance(e, (NotApplied, OutcomeUnknown)) else type(e).__name__
        return Outcome(True, False, "; ".join(changed), "", f"{step} failed ({why}) after {', '.join(changed)}; {sent}")

    if contact is None:
        contact_id, source = w.create_contact(name=i["name"], email=email, inbox_id=inbox)
        changed.append(f"contact/{contact_id}")
    else:
        contact_id, source = int(contact["id"]), ""
    try:
        conv = next((c["id"] for c in w.contact_conversations(contact_id)
                     if isinstance(c.get("id"), int) and int(c.get("inbox_id") or 0) == inbox and c.get("status") != "resolved"), None)
        if conv is None:
            source = source or w.contact_inbox_source(contact_id, inbox)
            conv = w.create_conversation(inbox_id=inbox, contact_id=contact_id, source_id=source)
            changed.append(f"conversation/{conv}")
    except Exception as e:  # noqa: BLE001
        if changed:
            return partial("opening the conversation", e)
        raise
    # the reservation, BEFORE the message: whatever happens next, the conversation already says this key was being sent
    try:
        from agentic_os.workflows.spec import text_mark  # noqa: PLC0415
        note = w.add_private_note(conv, f"Sending through a governed workflow {tag(key)}: the message approved in request {rid} "
                                        f"[{text_mark(i['text'])}]\n\n— {footer}")
    except Exception as e:  # noqa: BLE001
        if changed and isinstance(e, NotApplied):
            return partial("recording the business key", e)
        raise
    changed.append(f"conversation/{conv}/note/{note}")
    try:
        msg = w.send_message(conv, i["text"])
    except NotApplied as e:
        return partial("sending the message", e, "nothing was sent to the customer; the reservation stays, so a new run for this record stops "
                                                  "and asks for a check before anything is sent")
    record = f"conversation/{conv}/message/{msg}"

    def check():
        found = next((m for m in every_message(w, conv) if m.get("id") == msg), None)
        if found is None:
            return False, "the message was not found in the conversation"
        if not _outgoing(found):
            return False, "the message is there but is not an outgoing message to the customer"
        if str(found.get("content") or "") != i["text"]:
            return False, "the message in the conversation differs from what was approved"
        return True, "the approved message is in the conversation as an outgoing message, after its business key"
    return _read_back(check, record)


# ── Twenty: a note or a task on a person ─────────────────────────────────────────
def _on_person(kind: str):
    def perform(w: Any, i: Mapping[str, Any], footer: str, rid: str) -> Any:
        from agentic_os.governed_writes.actions import _SHADOW, Outcome, _read_back  # noqa: PLC0415
        pid, key = i["person_id"], i["key"]
        w.record("people", "person", pid)                              # the person exists, before anything is written
        listed = w.notes_of if kind == "note" else w.tasks_of
        mine = [r for r in listed("person", pid) if tag(key) in str((r.get("bodyV2") or {}).get("markdown") or "")]
        if mine:
            return Outcome(False, True, str(mine[0].get("id", "")), f"a {kind} with this business key is already on the person",
                           "already written; nothing was changed")
        if w.shadow:
            return _SHADOW
        body = f"{i['text']}\n\n{tag(key)} — {footer}"
        if kind == "note":
            made = w.create_note(i["title"], body)
        else:
            made = w.create_task(i["title"], body, f"{i['due']}T09:00:00.000Z" if i.get("due") else "")
        targets = [("person", pid)] + ([("company", i["company_id"])] if i.get("company_id") else [])
        for target, tid in targets:
            try:
                w.link("noteTargets" if kind == "note" else "taskTargets", made, target, tid)
            except Exception as e:  # noqa: BLE001 - the record exists; only its link is missing
                why = str(e) if isinstance(e, (NotApplied, OutcomeUnknown)) else type(e).__name__
                return Outcome(True, False, made, "", f"the {kind} was created but not linked to the {target} ({why}): link it in Twenty")

        def check():
            got = next((r for r in listed("person", pid) if str(r.get("id")) == made), None)
            if got is None:
                return False, f"the {kind} was not found on the person"
            ok = got.get("title") == i["title"] and tag(key) in str((got.get("bodyV2") or {}).get("markdown") or "")
            return ok, f"the {kind} is on the person as approved" if ok else f"the {kind} on the person differs from what was approved"
        return _read_back(check, made)
    return perform


# ── the group: one approval for the steps of one workflow stage ─────────────────
def _members(i: Mapping[str, Any]) -> List[Any]:
    from agentic_os.governed_writes.actions import ACTIONS  # noqa: PLC0415
    return [(ACTIONS[s["action"]], s["inputs"]) for s in i["steps"]]


def check_steps(i: Mapping[str, Any], *, tenant: str, writers: Any) -> List[Dict[str, str]]:
    """Every step valid for its own action, of an application this tenant is granted and that is connected: what the approver will see,
    one line per change. Raises ``NotApplied`` with the reason otherwise (nothing has been written)."""
    from agentic_os.governed_writes.actions import ACTIONS, reserved_marker  # noqa: PLC0415
    from agentic_os.governed_writes.authorization import tenant_may_use_app  # noqa: PLC0415
    from agentic_os.schema_check import SchemaError, validate  # noqa: PLC0415
    names = [s["action"] for s in i["steps"]]
    if len(set(names)) != len(names):
        raise NotApplied("a workflow request groups each kind of change at most once")
    out = []
    for n, s in enumerate(i["steps"], 1):
        if s["action"] not in BUNDLEABLE or s["action"] not in ACTIONS:
            raise NotApplied(f"step {n}: {s['action']} cannot be part of a workflow request")
        spec = ACTIONS[s["action"]]
        try:
            validate(dict(s["inputs"]), spec.input_schema)
        except SchemaError as e:
            raise NotApplied(f"step {n} ({s['action']}): {e}") from None
        if reserved_marker(s["inputs"]):
            raise NotApplied(f"step {n}: its text holds a marker reserved for approval records")
        if s["action"] == "support.request_outreach" and not messages_allowed():
            raise NotApplied(f"step {n}: messages to customers are turned off on this installation ({ENV_SETTING})")
        if "key" in s["inputs"]:
            from agentic_os.workflows.spec import key_verifies  # noqa: PLC0415
            if not (isinstance(i.get("stage"), str) and isinstance(i.get("subject"), list)
                    and key_verifies(s["inputs"]["key"], i["template"], i["stage"], i["subject"])):
                raise NotApplied(f"step {n}: its business key is not this installation's key for this stage and record")
        if not tenant_may_use_app(tenant, spec.app):
            raise NotApplied(f"step {n}: this tenant is not granted {spec.app}")
        if writers is None or writers.get(spec.app) is None:
            raise NotApplied(f"step {n}: {spec.app} is not connected")
        out.append({"app": spec.app, "action": spec.name, "says": spec.preview(s["inputs"])})
    return out


def prepare_steps(context: Any, writers: Any, i: Mapping[str, Any]) -> Dict[str, Any]:
    changes = check_steps(i, tenant=getattr(context, "tenant", ""), writers=writers)
    apps = sorted({c["app"] for c in changes})
    show = []
    for n, (c, s) in enumerate(zip(changes, i["steps"]), 1):
        text = s["inputs"].get("text")
        says = c["says"]
        if s["action"] == "erp.request_draft_purchase_order":         # every line of the order, not only how many
            says += ": " + "; ".join(f"{l['item_code']} × {l['qty']:g}" for l in s["inputs"]["items"])
        show.append([f"Change {n} of {len(changes)} ({c['app']})", says + (f": “{text}”" if isinstance(text, str) and text else "")])
    return {"summary": f"{i['title']}: {len(changes)} change(s) in {', '.join(apps)}"[:300], "workflow": i["template"], "changes": changes,
            "show": show}


def perform_steps(writers: Any, i: Mapping[str, Any], footer: str, rid: str, context: Any) -> Any:
    from agentic_os.governed_writes.actions import Outcome  # noqa: PLC0415
    check_steps(i, tenant=getattr(context, "tenant", ""), writers=writers)        # again, at the moment of writing
    done: List[Any] = []
    keyed_done = False                    # a step that carries the business key found it already written: the stage was carried out before
    for n, (spec, inputs) in enumerate(_members(i), 1):
        if keyed_done and "key" not in inputs:
            done.append((spec, Outcome(False, True, "", "", f"{spec.name} not repeated: the business key shows this stage was already carried out")))
            continue
        anything = any(o.executed for _, o in done)
        try:
            o = spec.perform(writers.get(spec.app), dict(inputs), footer, rid)
        except Exception as e:  # noqa: BLE001
            if not anything:
                raise                                                   # nothing was changed by this request: the usual outcome
            why = str(e) if isinstance(e, (NotApplied, OutcomeUnknown)) else type(e).__name__
            kind = "may have been carried out (check it)" if not isinstance(e, NotApplied) else "was not carried out"
            rest = len(i["steps"]) - n
            return Outcome(True, False, _record(done), _read(done),
                           f"step {n} ({spec.name}) {kind}: {why}" + (f"; {rest} later step(s) were not attempted" if rest else ""))
        done.append((spec, o))
        keyed_done = keyed_done or (not o.executed and o.verified and "key" in inputs)
        if o.executed and not o.verified and not o.read_back:            # a step that only partly happened stops the rest
            rest = len(i["steps"]) - n
            return Outcome(True, False, _record(done), _read(done),
                           f"step {n} ({spec.name}): {o.note}" + (f"; {rest} later step(s) were not attempted" if rest else ""))
    executed = any(o.executed for _, o in done)
    verified = all(o.verified for _, o in done)
    return Outcome(executed, verified, _record(done), _read(done), "; ".join(o.note for _, o in done if o.note))


def _record(done: List[Any]) -> str:
    return "; ".join(f"{s.app}:{o.record}" for s, o in done if o.record)[:900]


def _read(done: List[Any]) -> str:
    return " / ".join(o.read_back for _, o in done if o.read_back)[:900]


class AppSet:
    """The writers of one deployment as one object, for the grouped request (``writers['workflows']``)."""

    def __init__(self, writers: Mapping[str, Any]) -> None:
        self._writers = writers

    def get(self, app: str) -> Any:
        return None if app == "workflows" else self._writers.get(app)


def actions() -> List[Any]:
    from agentic_os.governed_writes.actions import WriteAction  # noqa: PLC0415
    person = {"type": "string", "pattern": _UUID}
    return [
        WriteAction("support.request_outreach", "chatwoot",
                    "Send ONE message to a customer through a Chatwoot inbox (their contact and conversation are found or opened), and record "
                    "the workflow's business key in an internal note beside it",
                    _schema(["inbox_id", "email", "name", "text", "key"], inbox_id={"type": "integer", "minimum": 1, "maximum": 2_000_000_000},
                            email=_text(254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"), name=_text(120), text=_text(4000), key=KEY),
                    lambda i: f"Send a message to {i['name']} <{i['email']}> through support inbox {i['inbox_id']} (the customer receives it)",
                    _outreach, served_by="workflows"),
        WriteAction("crm.request_note", "twenty", "Add a note to a person in the CRM",
                    _schema(["person_id", "title", "text", "key"], person_id=person, title=_text(200), text=_text(4000), key=KEY),
                    lambda i: f"Add the note “{i['title']}” to a CRM person", _on_person("note"), served_by="workflows"),
        WriteAction("crm.request_task", "twenty", "Add a task about a person (and their company) in the CRM",
                    _schema(["person_id", "title", "text", "key"], person_id=person, title=_text(200), text=_text(4000), key=KEY,
                            due=_text(10, pattern=_DATE), company_id=person),
                    lambda i: f"Add the task “{i['title']}” to a CRM person" + (" and their company" if i.get("company_id") else "")
                    + (f", due {i['due']}" if i.get("due") else ""),
                    _on_person("task"), served_by="workflows"),
        WriteAction("workflows.request_steps", "workflows",
                    "Approve the changes of one stage of a workflow together: each one is listed, checked and read back on its own",
                    _schema(["template", "title", "steps"], template=_text(41, pattern=_TEMPLATE), title=_text(120),
                            stage=_text(41, pattern=_TEMPLATE),
                            subject={"type": "array", "minItems": 1, "maxItems": 6, "items": _text(200)},
                            steps={"type": "array", "minItems": 1, "maxItems": MAX_STEPS, "items": _schema(
                                ["action", "inputs"], action={"type": "string", "enum": list(BUNDLEABLE)}, inputs={"type": "object"})}),
                    lambda i: f"{i['title']}: {len(i['steps'])} change(s)",
                    perform_steps, served_by="workflows", prepare=prepare_steps),
    ]


__all__ = ["BUNDLEABLE", "AppSet", "actions", "check_steps", "tag", "KEY", "MAX_STEPS", "every_message", "setting", "messages_allowed",
           "ENV_SETTING"]
