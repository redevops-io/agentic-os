"""The four ready-to-run templates: lead to follow-up, overdue invoice recovery, support escalation, month-end payment correction.

Each one is a :class:`~agentic_os.workflows.spec.TemplateSpec` (what it needs, its steps) and two functions the runner calls:

* ``candidates(env, sample)``: the records one run can be about (new leads, overdue invoices, urgent conversations, correctable payments),
  read from the connected applications; ``sample`` keeps only synthetic records (addresses under the reserved example domains);
* ``plan(env, subject_id)``: reads what the run needs, resolves the person's context, drafts the text and returns the governed writes it
  will propose. It never writes.

Lead to follow-up re-applies workflow W1 of the integration branch (``agentic_os/integration/w1.py`` on ``qual/int-real-services``: lead,
person's context, drafted follow-up, approval of exactly that message, send, CRM record) on the kernel's governed writes, so that it runs
here without that branch's separate outbound boundary.
"""
from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional

from agentic_os.governed_writes.apps import NotApplied
from agentic_os.user_context import ContextKey, ContextSupport

from .connections import link
from .spec import Need, Plan, Stage, StepSpec, TemplateSpec, stage_key

#: domains reserved for examples and tests (RFC 2606 / RFC 6761): a record there is synthetic sample data
_SAMPLE = re.compile(r"@([a-z0-9-]+\.)*(example\.(com|org|net)|example|invalid|test)$", re.I)
GROUP = "workflows.request_steps"


def is_sample(email: Any) -> bool:
    return bool(_SAMPLE.search(str(email or "").strip()))


@dataclass
class Env:
    """What a template's functions are given: the clients of the connected apps, the person's context for this template, the time."""
    clients: Mapping[str, Any]
    context: Any                                   # agentic_os.user_context Resolution for this template's capability
    today: _dt.date
    web: Callable[[str], str] = lambda app: ""
    tenant: str = ""
    used: List[Dict[str, Any]] = field(default_factory=list)

    def client(self, app: str) -> Any:
        return self.clients.get(app)

    def value(self, key: str) -> Any:
        """A context value in force, recorded as used (with the entry it came from, or "default")."""
        v = (self.context.values if self.context is not None else {}).get(key)
        src = (self.context.sources if self.context is not None else {}).get(key, "default")
        if not any(u["key"] == key for u in self.used):
            self.used.append({"key": key, "value": v, "entry": src})
        return v


def _first(name: str) -> str:
    return (name or "").strip().split(" ")[0] or "there"


def _money(v: Any) -> str:
    d = Decimal(str(v or 0)).quantize(Decimal("0.01"))
    return f"{d:,}"


def _fact(facts: List[dict], step: str, app: str, label: str, value: Any, url: str = "") -> None:
    facts.append({"step": step, "app": app, "label": label, "value": value, "link": url})


def _inbox(env: Env, key: str, plan: Plan) -> Optional[int]:
    """The Chatwoot inbox that sends: the person's choice, or the only inbox there is."""
    chosen = env.value(key)
    cw = env.client("chatwoot")
    boxes = cw.inboxes()
    ids = [int(b["id"]) for b in boxes if isinstance(b.get("id"), int)]
    if chosen:
        if int(chosen) in ids:
            return int(chosen)
        plan.blocked.append(f"the support inbox {chosen} chosen in Your context ({key}) does not exist in Chatwoot")
        return None
    if len(ids) == 1:
        return ids[0]
    plan.blocked.append("Chatwoot has " + ("no inbox" if not ids else f"{len(ids)} inboxes") +
                        f": choose the one that sends in Your context ({key})")
    return None


def _support_history(env: Env, email: str, facts: List[dict], step: str) -> None:
    cw = env.client("chatwoot")
    contacts = cw.find_contacts(email)
    if not contacts:
        _fact(facts, step, "chatwoot", "Earlier conversations", 0)
        return
    convs = cw.contact_conversations(int(contacts[0]["id"]))
    acct = {"account_id": getattr(cw, "account_id", "1")}
    _fact(facts, step, "chatwoot", "Earlier conversations", len(convs),
          link(env.web("chatwoot"), "chatwoot", "", convs[0]["id"], acct) if convs else "")


# ═══ 1. Lead to follow-up ═══════════════════════════════════════════════════════════════════════════════════════════════════════════
LEAD = TemplateSpec(
    id="lead_followup", title="Lead to follow-up",
    summary="A new lead in Twenty gets a follow-up written from your context. You approve exactly that message; it is sent from your support "
            "inbox in Chatwoot and a note is added to the lead in Twenty.",
    subject="a lead (a person) in Twenty",
    needs=(Need("twenty", "the lead, and where the note of what was sent goes"), Need("chatwoot", "sends the follow-up from your support inbox"),
           Need("listmonk", "stops the follow-up when the address is blocklisted or unsubscribed from every list", required=False)),
    steps=(
        StepSpec("read_lead", "Read the lead", "read", "twenty", "the person, their company and the notes already on them"),
        StepSpec("check_consent", "Check the address may be written to", "read", "listmonk",
                 "the address in Listmonk: blocklisted or unsubscribed from every list means nothing is sent"),
        StepSpec("read_history", "Look for earlier conversations", "read", "chatwoot", "conversations with this address"),
        StepSpec("draft", "Draft the follow-up", "draft", "", "the message, from your context and what was read",
                 context=("lead_followup.offer", "lead_followup.tone", "lead_followup.sign_off")),
        StepSpec("send", "Send the follow-up", "write", "chatwoot", "one outgoing message to the lead", context=("lead_followup.inbox_id",),
                 stage="follow_up", action="support.request_outreach", business_key="the CRM person",
                 read_back="the approved message is in the conversation as an outgoing message"),
        StepSpec("note", "Note it on the lead", "write", "twenty", "a note on the person with what was sent",
                 stage="follow_up", action="crm.request_note", business_key="the CRM person", read_back="the note is on the person"),
    ),
    capability_id="acquisition.lead_followup", sample_hint="leads whose address is under an example domain (example.com, .invalid)")

LEAD_CONTEXT = ContextSupport(
    LEAD.capability_id, title="Lead to follow-up", terms=False,
    summary="How your follow-ups to new leads are written and sent.",
    keys=(
        ContextKey("lead_followup.offer", "preference", "string", "What you offer a new lead.", default="a short call",
                   effect="Named in the follow-up: “We would like to arrange <offer>.”"),
        ContextKey("lead_followup.tone", "preference", "string", "How the follow-up reads.", choices=("friendly", "formal"), default="friendly",
                   effect="Chooses the wording of the follow-up."),
        ContextKey("lead_followup.sign_off", "preference", "string", "The line the follow-up ends with (your name, your company).",
                   effect="Ends the follow-up."),
        ContextKey("lead_followup.inbox_id", "preference", "integer", "The Chatwoot inbox follow-ups are sent from.", minimum=1,
                   effect="Chooses the support inbox that sends (needed when Chatwoot has more than one)."),
        ContextKey("lead_followup.max_age_days", "constraint", "integer", "Only offer leads created within this many days.", minimum=1,
                   maximum=3650, restrictive="max", default=90, effect="Older leads are not listed."),
    ))


def lead_candidates(env: Env, sample: bool) -> List[Dict[str, Any]]:
    tw = env.client("twenty")
    people = tw.find_people("", limit=60)
    oldest = env.today - _dt.timedelta(days=int(env.value("lead_followup.max_age_days") or 90))
    out = []
    for p in people:
        email = str((p.get("emails") or {}).get("primaryEmail") or "")
        made = str(p.get("createdAt") or "")[:10]
        if not email or (made and made < oldest.isoformat()) or (sample and not is_sample(email)):
            continue
        name = " ".join(x for x in ((p.get("name") or {}).get("firstName"), (p.get("name") or {}).get("lastName")) if x)
        out.append({"id": str(p["id"]), "label": name or email, "detail": f"{email} · added {made}", "sample": is_sample(email),
                    "link": link(env.web("twenty"), "twenty", "person", p["id"])})
    return out


def lead_plan(env: Env, subject_id: str) -> Plan:
    tw = env.client("twenty")
    person = tw.record("people", "person", subject_id)
    email = str((person.get("emails") or {}).get("primaryEmail") or "")
    first = str((person.get("name") or {}).get("firstName") or "")
    last = str((person.get("name") or {}).get("lastName") or "")
    name = f"{first} {last}".strip() or email
    plan = Plan(LEAD.id, {"id": subject_id, "label": name, "sample": is_sample(email)})
    _fact(plan.facts, "read_lead", "twenty", "Lead", f"{name} <{email}>", link(env.web("twenty"), "twenty", "person", subject_id))
    company = ""
    if person.get("companyId"):
        c = tw.record("companies", "company", str(person["companyId"]))
        company = str(c.get("name") or "")
        _fact(plan.facts, "read_lead", "twenty", "Company", company, link(env.web("twenty"), "twenty", "company", c.get("id")))
    notes = tw.notes_of("person", subject_id)
    _fact(plan.facts, "read_lead", "twenty", "Notes already on the lead", len(notes))
    if not email:
        plan.blocked.append("the lead has no email address in Twenty")
        return plan
    lm = env.client("listmonk")
    if lm is not None:
        sub = lm.subscriber(email)
        lists = (sub or {}).get("lists") or []
        if sub and (sub.get("status") == "blocklisted" or (lists and all(l.get("subscription_status") == "unsubscribed" for l in lists))):
            plan.blocked.append("Listmonk says this address is blocklisted or unsubscribed from every list: no follow-up is sent")
        _fact(plan.facts, "check_consent", "listmonk", "Listmonk", "not a subscriber" if not sub else str(sub.get("status")))
    else:
        plan.notes.append("Listmonk is not connected: the address was not checked against your unsubscribes and blocklist")
    _support_history(env, email, plan.facts, "read_history")
    offer, tone, sign = env.value("lead_followup.offer") or "a short call", env.value("lead_followup.tone") or "friendly", env.value("lead_followup.sign_off")
    if tone == "formal":
        text = (f"Dear {name}, thank you for your enquiry. We would welcome the opportunity to arrange {offer}. "
                "Please let us know a time that is convenient for you.")
    else:
        text = f"Hello {_first(first or name)}, thanks for your enquiry. We would like to arrange {offer}. When suits you?"
    if sign:
        text += f"\n\n{sign}"
    plan.draft = {"step": "draft", "text": text, "model": "none"}
    inbox = _inbox(env, "lead_followup.inbox_id", plan)
    if plan.blocked or inbox is None:
        return plan
    plan.stages.append(Stage("follow_up", f"{LEAD.title}: {name}", GROUP, {"template": LEAD.id, "title": f"{LEAD.title}: {name}"[:120], "steps": [
        {"action": "support.request_outreach", "inputs": {"inbox_id": inbox, "email": email, "name": name[:120], "text": text, "key": ""}},
        {"action": "crm.request_note", "inputs": {"person_id": subject_id, "title": "Follow-up sent",
                                                   "text": f"Follow-up sent from support inbox {inbox}:\n\n{text}", "key": ""}},
    ]}, ["lead_followup", subject_id], ["send", "note"]))
    return plan


# ═══ 2. Overdue invoice recovery ════════════════════════════════════════════════════════════════════════════════════════════════════
INVOICE = TemplateSpec(
    id="invoice_recovery", title="Overdue invoice recovery",
    summary="An overdue invoice in ERPNext (or Lago) gets a reminder written from your context and what the customer's records say. You "
            "approve exactly that reminder; it is sent from your support inbox and a comment is added to the invoice in ERPNext.",
    subject="an overdue sales invoice in ERPNext, or an overdue invoice in Lago",
    needs=(Need("erpnext", "the overdue invoice, the customer's address, and where the comment goes"),
           Need("chatwoot", "sends the reminder and shows earlier conversations"),
           Need("twenty", "the customer's history in the CRM", required=False),
           Need("lago", "overdue invoices from billing", required=False)),
    steps=(
        StepSpec("read_invoice", "Read the overdue invoice", "read", "erpnext", "the invoice, its customer and the customer's address"),
        StepSpec("read_billing", "Read billing", "read", "lago", "overdue invoices in Lago"),
        StepSpec("read_crm", "Read the customer's CRM history", "read", "twenty", "the customer's company or person and their notes"),
        StepSpec("read_support", "Read earlier conversations", "read", "chatwoot", "conversations with the customer's address"),
        StepSpec("draft", "Draft the reminder", "draft", "", "the reminder, from your context and the invoice",
                 context=("invoice_reminder.tone", "invoice_reminder.sign_off", "invoice_reminder.grace_days", "invoice_reminder.min_amount")),
        StepSpec("send", "Send the reminder", "write", "chatwoot", "one outgoing message to the customer", context=("invoice_reminder.inbox_id",),
                 stage="reminder", action="support.request_outreach", business_key="the invoice",
                 read_back="the approved reminder is in the conversation as an outgoing message"),
        StepSpec("comment", "Comment on the invoice", "write", "erpnext", "a comment on the sales invoice saying the reminder was sent",
                 stage="reminder", action="erp.request_comment", business_key="the invoice", read_back="the comment is on the invoice"),
    ),
    capability_id="finance.invoice_recovery", sample_hint="invoices of customers whose address is under an example domain")

INVOICE_CONTEXT = ContextSupport(
    INVOICE.capability_id, title="Overdue invoice recovery", terms=False,
    summary="When and how your payment reminders are written and sent.",
    keys=(
        ContextKey("invoice_reminder.tone", "preference", "string", "How the reminder reads.", choices=("friendly", "firm"), default="friendly",
                   effect="Chooses the wording of the reminder."),
        ContextKey("invoice_reminder.sign_off", "preference", "string", "The line the reminder ends with.", effect="Ends the reminder."),
        ContextKey("invoice_reminder.inbox_id", "preference", "integer", "The Chatwoot inbox reminders are sent from.", minimum=1,
                   effect="Chooses the support inbox that sends."),
        ContextKey("invoice_reminder.grace_days", "constraint", "integer", "Do not remind until an invoice is this many days overdue.", minimum=0,
                   maximum=365, restrictive="min", default=0, effect="Invoices overdue for fewer days are not offered."),
        ContextKey("invoice_reminder.min_amount", "constraint", "number", "Do not remind about less than this outstanding amount.", minimum=0,
                   restrictive="min", default=0, effect="Smaller amounts are not offered."),
    ))


def _erp_email(erp: Any, customer: str) -> str:
    """The customer's address: its contacts' (ERPNext links a contact to a customer through the contact's links)."""
    rows = erp.read_list("Contact", ["name", "email_id"], [["Dynamic Link", "link_doctype", "=", "Customer"], ["Dynamic Link", "link_name", "=", customer]], 20)
    return next((str(r["email_id"]) for r in rows if r.get("email_id")), "")


def _erp_customers(erp: Any, email: str) -> List[str]:
    """The ERPNext customers a contact with this address is linked to."""
    out: List[str] = []
    for c in erp.read_list("Contact", ["name"], [["email_id", "=", email]], 20):
        for l in erp.document("Contact", str(c["name"])).get("links") or []:
            if l.get("link_doctype") == "Customer" and l.get("link_name") not in out:
                out.append(str(l["link_name"]))
    return out


def _overdue_erp(env: Env) -> List[dict]:
    erp = env.client("erpnext")
    if erp is None:
        return []
    rows = erp.read_list("Sales Invoice", ["name", "customer", "due_date", "outstanding_amount", "grand_total", "currency", "status"],
                         [["docstatus", "=", 1], ["outstanding_amount", ">", 0], ["due_date", "<", env.today.isoformat()]], 100)
    grace, least = int(env.value("invoice_reminder.grace_days") or 0), float(env.value("invoice_reminder.min_amount") or 0)
    out = []
    for r in rows:
        days = (env.today - _dt.date.fromisoformat(str(r["due_date"])[:10])).days
        if days >= max(1, grace) and float(r.get("outstanding_amount") or 0) >= least:
            out.append({**r, "days_overdue": days})
    return out


def invoice_candidates(env: Env, sample: bool) -> List[Dict[str, Any]]:
    out = []
    erp = env.client("erpnext")
    for r in _overdue_erp(env):
        email = _erp_email(erp, str(r["customer"]))
        if sample and not is_sample(email):
            continue
        out.append({"id": f"erpnext:{r['name']}", "label": f"{r['name']} · {r['customer']}",
                    "detail": f"{_money(r['outstanding_amount'])} {r.get('currency') or ''} outstanding, {r['days_overdue']} days overdue",
                    "sample": is_sample(email), "link": link(env.web("erpnext"), "erpnext", "Sales Invoice", r["name"])})
    lago = env.client("lago")
    if lago is not None:
        least = float(env.value("invoice_reminder.min_amount") or 0)
        for inv in lago.overdue_invoices():
            cust = inv.get("customer") or {}
            email = str(cust.get("email") or "")
            amount = Decimal(str(inv.get("total_amount_cents") or 0)) / 100
            if (sample and not is_sample(email)) or float(amount) < least:
                continue
            out.append({"id": f"lago:{inv['lago_id']}", "label": f"{inv.get('number') or inv['lago_id']} · {cust.get('name') or email}",
                        "detail": f"{_money(amount)} {inv.get('currency') or ''} in Lago, overdue", "sample": is_sample(email),
                        "link": link(env.web("lago"), "lago", "customer", cust.get("lago_id"))})
    return out


def invoice_plan(env: Env, subject_id: str) -> Plan:
    source, _, ident = subject_id.partition(":")
    erp = env.client("erpnext")
    plan = Plan(INVOICE.id, {"id": subject_id, "label": ident, "sample": False})
    if source == "erpnext":
        inv = erp.document("Sales Invoice", ident)
        if int(inv.get("docstatus") or 0) != 1 or float(inv.get("outstanding_amount") or 0) <= 0:
            plan.blocked.append(f"{ident} is not a submitted invoice with an amount outstanding")
            return plan
        customer, email = str(inv["customer"]), _erp_email(erp, str(inv["customer"]))
        number, currency = ident, str(inv.get("currency") or "")
        outstanding, due = inv.get("outstanding_amount"), str(inv.get("due_date") or "")[:10]
        erp_doc: Optional[tuple] = ("Sales Invoice", ident)
        _fact(plan.facts, "read_invoice", "erpnext", "Invoice", f"{ident}: {_money(outstanding)} {currency} outstanding, due {due}",
              link(env.web("erpnext"), "erpnext", "Sales Invoice", ident))
    elif source == "lago" and env.client("lago") is not None:
        inv = env.client("lago").invoice(ident)
        cust = inv.get("customer") or {}
        customer, email = str(cust.get("name") or cust.get("external_id") or ""), str(cust.get("email") or "")
        number, currency = str(inv.get("number") or ident), str(inv.get("currency") or "")
        outstanding = Decimal(str(inv.get("total_amount_cents") or 0)) / 100
        due = str(inv.get("payment_due_date") or "")[:10]
        _fact(plan.facts, "read_billing", "lago", "Invoice", f"{number}: {_money(outstanding)} {currency}, due {due}",
              link(env.web("lago"), "lago", "customer", cust.get("lago_id")))
        found = [c for c in erp.read_list("Customer", ["name", "customer_name"], [["customer_name", "=", customer]], 5)] if customer else []
        erp_doc = ("Customer", str(found[0]["name"])) if found else None
        if erp_doc is None:
            plan.notes.append(f"ERPNext has no customer named {customer!r}: the reminder is sent without an ERPNext comment")
    else:
        raise NotApplied("unknown invoice")
    plan.subject.update(label=f"{number} · {customer}", sample=is_sample(email))
    _fact(plan.facts, "read_invoice", "erpnext", "Customer", f"{customer} <{email or 'no address'}>")
    if not email:
        plan.blocked.append(f"the customer {customer} has no email address on record")
        return plan
    tw = env.client("twenty")
    if tw is not None:
        people = tw.people_by_email(email)
        if people:
            pid = str(people[0]["id"])
            _fact(plan.facts, "read_crm", "twenty", "CRM person", f"{len(tw.notes_of('person', pid))} note(s)", link(env.web("twenty"), "twenty", "person", pid))
        else:
            _fact(plan.facts, "read_crm", "twenty", "CRM person", "not in the CRM")
    _support_history(env, email, plan.facts, "read_support")
    tone, sign = env.value("invoice_reminder.tone") or "friendly", env.value("invoice_reminder.sign_off")
    env.value("invoice_reminder.grace_days")
    env.value("invoice_reminder.min_amount")
    amount = f"{_money(outstanding)} {currency}".strip()
    if tone == "firm":
        text = (f"Dear {customer}, invoice {number} for {amount} was due on {due} and is still unpaid. Please arrange payment now, or tell us "
                "if there is a reason it cannot be paid.")
    else:
        text = (f"Hello {customer}, a friendly reminder that invoice {number} for {amount} was due on {due}. If it is already on its way, "
                "thank you; if anything is unclear, just reply here.")
    if sign:
        text += f"\n\n{sign}"
    plan.draft = {"step": "draft", "text": text, "model": "none"}
    inbox = _inbox(env, "invoice_reminder.inbox_id", plan)
    if plan.blocked or inbox is None:
        return plan
    steps: List[dict] = [{"action": "support.request_outreach", "inputs": {"inbox_id": inbox, "email": email, "name": customer[:120], "text": text, "key": ""}}]
    done = ["send"]
    if erp_doc is not None:
        steps.append({"action": "erp.request_comment", "inputs": {"doctype": erp_doc[0], "name": erp_doc[1],
                                                                  "text": f"Payment reminder for {number} ({amount}) sent from support inbox {inbox}."}})
        done.append("comment")
    plan.stages.append(Stage("reminder", f"{INVOICE.title}: {number}", GROUP, {"template": INVOICE.id, "title": f"{INVOICE.title}: {number}"[:120],
                                                                          "steps": steps}, ["invoice_recovery", subject_id], done))
    return plan


# ═══ 3. Support escalation ══════════════════════════════════════════════════════════════════════════════════════════════════════════
ESCALATION = TemplateSpec(
    id="support_escalation", title="Support escalation",
    summary="An urgent Chatwoot conversation gets the customer's account (Twenty) and open orders (ERPNext) put together: an internal note "
            "for the agent, a task in the CRM and, when you name a supplier, a DRAFT replacement order in ERPNext. You approve them together.",
    subject="an urgent open conversation in Chatwoot",
    needs=(Need("chatwoot", "the urgent conversation, and where the internal note goes"), Need("twenty", "the account, and where the task goes"),
           Need("erpnext", "the customer's open orders, and where a draft replacement order goes")),
    steps=(
        StepSpec("read_conversation", "Read the conversation", "read", "chatwoot", "the conversation, the customer and their last message"),
        StepSpec("read_account", "Read the account", "read", "twenty", "the person and their company"),
        StepSpec("read_orders", "Read open orders", "read", "erpnext", "the customer's submitted sales orders that are not completed"),
        StepSpec("draft", "Draft the escalation", "draft", "", "the internal note, the task and the replacement order",
                 context=("escalation.owner", "escalation.due_days", "escalation.supplier")),
        StepSpec("private_note", "Internal note", "write", "chatwoot", "a private note in the conversation (the customer never sees it)",
                 stage="escalate", action="support.request_private_note", business_key="the conversation",
                 read_back="the note is in the conversation and is private"),
        StepSpec("crm_task", "CRM task", "write", "twenty", "a task about the person", stage="escalate", action="crm.request_task",
                 business_key="the conversation", read_back="the task is on the person"),
        StepSpec("draft_order", "Draft replacement order", "write", "erpnext", "a DRAFT purchase order: nothing is ordered until someone submits it",
                 stage="escalate", action="erp.request_draft_purchase_order", business_key="the conversation",
                 read_back="the purchase order is a draft with the approved supplier and lines"),
    ),
    capability_id="operations.support_escalation", sample_hint="conversations with a customer whose address is under an example domain")

ESCALATION_CONTEXT = ContextSupport(
    ESCALATION.capability_id, title="Support escalation", terms=False,
    summary="Who escalations go to and what is proposed for them.",
    keys=(
        ContextKey("escalation.owner", "preference", "string", "Who an escalation's CRM task is for.", effect="Named in the task."),
        ContextKey("escalation.due_days", "preference", "integer", "Days until the CRM task is due.", minimum=0, maximum=60, default=1,
                   effect="Sets the task's due date."),
        ContextKey("escalation.supplier", "preference", "string", "The supplier a replacement order is drafted for (its ERPNext name).",
                   effect="With it, a DRAFT replacement order for the open order's lines is proposed; without it, none is."),
    ))


def escalation_candidates(env: Env, sample: bool) -> List[Dict[str, Any]]:
    cw = env.client("chatwoot")
    out = []
    acct = {"account_id": getattr(cw, "account_id", "1")}
    for c in cw.list_conversations(status="open"):
        if c.get("priority") != "urgent" and "urgent" not in (c.get("labels") or []):
            continue
        sender = ((c.get("meta") or {}).get("sender") or {})
        email = str(sender.get("email") or "")
        if sample and not is_sample(email):
            continue
        out.append({"id": str(c["id"]), "label": f"#{c['id']} · {sender.get('name') or email}", "detail": "urgent", "sample": is_sample(email),
                    "link": link(env.web("chatwoot"), "chatwoot", "", c["id"], acct)})
    return out


def escalation_plan(env: Env, subject_id: str) -> Plan:
    cw, tw, erp = env.client("chatwoot"), env.client("twenty"), env.client("erpnext")
    conv = cw.conversation(int(subject_id))
    sender = ((conv.get("meta") or {}).get("sender") or {})
    email, name = str(sender.get("email") or ""), str(sender.get("name") or "")
    plan = Plan(ESCALATION.id, {"id": subject_id, "label": f"#{subject_id} · {name or email}", "sample": is_sample(email)})
    acct = {"account_id": getattr(cw, "account_id", "1")}
    if conv.get("status") != "open":
        plan.blocked.append(f"conversation {subject_id} is not open")
        return plan
    from agentic_os.governed_writes.workflow_actions import every_message  # noqa: PLC0415
    msgs = every_message(cw, int(subject_id))                     # every page: an old note with the key is still found
    key = stage_key(ESCALATION.id, "escalate", ["support_escalation", subject_id])
    if any(m.get("private") is True and f"[{key}]" in str(m.get("content") or "") for m in msgs):
        plan.blocked.append(f"this conversation was already escalated by this workflow (its private note carries [{key}])")
    inbound = [m for m in msgs if m.get("message_type") in (0, "incoming") and not m.get("private")]
    said = str(inbound[-1].get("content") or "")[:300] if inbound else ""
    _fact(plan.facts, "read_conversation", "chatwoot", "Conversation", f"#{subject_id} from {name} <{email}> ({conv.get('priority') or 'labelled urgent'})",
          link(env.web("chatwoot"), "chatwoot", "", subject_id, acct))
    _fact(plan.facts, "read_conversation", "chatwoot", "Last message", said)
    people = tw.people_by_email(email) if email else []
    person = people[0] if people else None
    company = ""
    if person:
        if person.get("companyId"):
            company = str(tw.record("companies", "company", str(person["companyId"])).get("name") or "")
        _fact(plan.facts, "read_account", "twenty", "Account", f"{name} · {company or 'no company'}", link(env.web("twenty"), "twenty", "person", person["id"]))
    else:
        _fact(plan.facts, "read_account", "twenty", "Account", "not in the CRM")
    customers = _erp_customers(erp, email) if email else []
    if not customers and company:
        customers = [r["name"] for r in erp.read_list("Customer", ["name"], [["customer_name", "=", company]], 5)]
    orders: List[dict] = []
    for cust in customers[:3]:
        orders += erp.read_list("Sales Order", ["name", "customer", "status", "delivery_date", "grand_total", "currency"],
                                [["customer", "=", cust], ["docstatus", "=", 1], ["status", "not in", ["Completed", "Closed", "Cancelled"]]], 20)
    _fact(plan.facts, "read_orders", "erpnext", "Open orders", ", ".join(o["name"] for o in orders) or "none",
          link(env.web("erpnext"), "erpnext", "Sales Order", orders[0]["name"]) if orders else "")
    owner, due_days, supplier = env.value("escalation.owner"), int(env.value("escalation.due_days") or 1), env.value("escalation.supplier")
    due = (env.today + _dt.timedelta(days=due_days)).isoformat()
    summary = (f"Escalated: {name or email}" + (f" ({company})" if company else "") + f". Open orders: {', '.join(o['name'] for o in orders) or 'none'}."
               + (f" Last message: “{said}”" if said else ""))
    plan.draft = {"step": "draft", "text": summary, "model": "none"}
    steps: List[dict] = [{"action": "support.request_private_note", "inputs": {"conversation_id": int(subject_id),
                                                                              "text": summary + (f" Owner: {owner}." if owner else "") + f" [{key}]"}}]
    done = ["private_note"]
    if person:
        steps.append({"action": "crm.request_task", "inputs": {"person_id": str(person["id"]), "title": f"Escalation: support conversation #{subject_id}",
                                                               "text": summary + (f"\n\nOwner: {owner}" if owner else ""), "due": due, "key": "",
                                                               **({"company_id": str(person["companyId"])} if person.get("companyId") else {})}})
        done.append("crm_task")
    else:
        plan.notes.append("the customer is not in the CRM: no task is proposed")
    if supplier and orders:
        so = erp.document("Sales Order", orders[0]["name"])
        lines = [{"item_code": str(l["item_code"]), "qty": float(l["qty"])} for l in (so.get("items") or [])[:20] if float(l.get("qty") or 0) > 0]
        if lines:
            steps.append({"action": "erp.request_draft_purchase_order", "inputs": {"supplier": str(supplier), "schedule_date": due, "items": lines}})
            done.append("draft_order")
    elif orders:
        plan.notes.append("no supplier is set in Your context (escalation.supplier): no replacement order is proposed")
    plan.stages.append(Stage("escalate", f"{ESCALATION.title}: conversation #{subject_id}", GROUP,
                             {"template": ESCALATION.id, "title": f"{ESCALATION.title}: conversation #{subject_id}", "steps": steps},
                             ["support_escalation", subject_id], done))
    return plan


# ═══ 4. Month-end payment correction ════════════════════════════════════════════════════════════════════════════════════════════════
CORRECTION = TemplateSpec(
    id="payment_correction", title="Month-end payment correction",
    summary="A received payment that the bank's own statement shows for another amount is proposed for correction in ERPNext (cancelled and "
            "entered again for the bank's amount). It is applied only after ANOTHER person than the one who launched it approves and attests, "
            "and the books are read back.",
    subject="a received payment that differs from the bank statement",
    needs=(Need("erpnext", "the payments, invoices and ledger, and where the correction is made"),),
    steps=(
        StepSpec("read_findings", "Read the month-end findings", "read", "erpnext",
                 "payments whose amount differs from the bank statement, and whether the statement rules out every other cause"),
        StepSpec("draft", "State the correction", "draft", "", "the correction: cancel the entry and enter it again for the bank's amount"),
        StepSpec("correct", "Correct the payment", "write", "erpnext", "cancels the payment entry and enters its amendment for the bank's amount",
                 stage="correction", action="economics.request_payment_correction", business_key="the payment entry",
                 read_back="the cancelled entry, its submitted amendment for the bank's amount, and the ledger", separation_of_duties=True),
    ),
    capability_id="finance.payment_correction", sample_hint="synthetic books only")

CORRECTION_CONTEXT = ContextSupport(CORRECTION.capability_id, title="Month-end payment correction", terms=False,
                                    summary="Nothing of your context changes a correction: it follows the bank's statement.", keys=())


def _discrepancies(env: Env) -> List[dict]:
    from agentic_os.agent_gateway.economics_capabilities import _discrepancies as found, _Reader  # noqa: PLC0415
    from agentic_os.governed_writes import payment_correction  # noqa: PLC0415
    erp = env.client("erpnext")
    if not payment_correction.enabled():
        raise NotApplied("payment corrections are not enabled on this installation (it needs the bank's statement exports)")
    return list(found(_Reader(erp), {}, erp, env.tenant).get("discrepancies") or [])


def correction_candidates(env: Env, sample: bool) -> List[Dict[str, Any]]:
    out = []
    for d in _discrepancies(env):
        c = d.get("correction") or {}
        if not c.get("may_be_proposed"):
            continue
        i = c["inputs"]
        out.append({"id": i["payment_entry"], "label": f"{i['payment_entry']} · {i['reference']}",
                    "detail": f"books {i['posted_amount']}, bank {i['bank_amount']}", "sample": False,
                    "link": link(env.web("erpnext"), "erpnext", "Payment Entry", i["payment_entry"])})
    return out


def correction_plan(env: Env, subject_id: str) -> Plan:
    plan = Plan(CORRECTION.id, {"id": subject_id, "label": subject_id, "sample": False})
    rows = [d for d in _discrepancies(env) if (d.get("correction") or {}).get("inputs", {}).get("payment_entry") == subject_id]
    if not rows:
        plan.blocked.append(f"no correctable difference was found for {subject_id}: the bank statement does not rule out every other cause")
        return plan
    i = rows[0]["correction"]["inputs"]
    _fact(plan.facts, "read_findings", "erpnext", "Difference", f"{subject_id} under {i['reference']}: books {i['posted_amount']}, bank {i['bank_amount']}",
          link(env.web("erpnext"), "erpnext", "Payment Entry", subject_id))
    plan.draft = {"step": "draft", "text": f"Cancel {subject_id} ({i['posted_amount']}) and enter it again for {i['bank_amount']}, the bank's amount.",
                  "model": "none"}
    plan.stages.append(Stage("correction", f"Correct {subject_id}", "economics.request_payment_correction", dict(i),
                             ["payment_correction", subject_id], ["correct"], separation_of_duties=True))
    return plan


@dataclass(frozen=True)
class Template:
    spec: TemplateSpec
    context: ContextSupport
    candidates: Callable[[Env, bool], List[Dict[str, Any]]]
    plan: Callable[[Env, str], Plan]


TEMPLATES: Dict[str, Template] = {t.spec.id: t for t in (
    Template(LEAD, LEAD_CONTEXT, lead_candidates, lead_plan),
    Template(INVOICE, INVOICE_CONTEXT, invoice_candidates, invoice_plan),
    Template(ESCALATION, ESCALATION_CONTEXT, escalation_candidates, escalation_plan),
    Template(CORRECTION, CORRECTION_CONTEXT, correction_candidates, correction_plan),
)}

def register(registry: Any = None) -> List[str]:
    """Make each template discoverable to Sidekick, and its context keys visible under Your context. Idempotent; registers only ids
    nothing else holds."""
    from agentic_os.sidekick.capability import CapabilityDomain, Maturity, SidekickCapability, default_registry  # noqa: PLC0415
    reg = registry or default_registry
    done: List[str] = []
    for t in TEMPLATES.values():
        cid = t.spec.capability_id
        if reg.get(cid) is not None:
            continue
        writes = tuple(dict.fromkeys(s.action for s in t.spec.steps if s.kind == "write" and s.action))
        reg.register(SidekickCapability(
            capability_id=cid, domain=CapabilityDomain(cid.split(".", 1)[0]), summary=t.spec.summary,
            intents=(t.spec.title.lower(),), required_provider_capabilities=tuple(n.app for n in t.spec.needs if n.required),
            candidate_actions=writes, authority_requirements=("person.launches", "person.approves_each_stage"),
            verification_contract="the plan is recomputed and compared by digest at launch; every change is a governed write, performed once per "
                                  "business key and read back from the application",
            maturity=Maturity.L2_GENERALIZED, status="COMPLETE", code_ref="agentic_os/workflows/templates.py", context_support=t.context))
        done.append(cid)
    return done


__all__ = ["TEMPLATES", "Template", "Env", "is_sample", "GROUP", "register"]
