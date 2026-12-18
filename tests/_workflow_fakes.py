"""In-memory Twenty, Chatwoot, ERPNext, Lago and Listmonk with the methods the workflow templates and their governed writes call.

Synthetic records only (addresses under ``.invalid``). ``fail`` makes one method raise, to test what a run does when an application refuses
or stops answering halfway.
"""
from __future__ import annotations

import itertools
from typing import Any, Dict, List, Optional

from agentic_os.governed_writes.apps import NotApplied, NotFound

TODAY = "2026-12-18"


class _Base:
    base_url = ""

    def __init__(self) -> None:
        self.fail: Dict[str, Exception] = {}
        self.calls: List[str] = []
        self._ids = itertools.count(100)

    def _hit(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise self.fail[name]

    def _next(self) -> int:
        return next(self._ids)


class FakeTwenty(_Base):
    base_url = "http://crm.test"

    def __init__(self) -> None:
        super().__init__()
        self.shadow = False
        self.people: Dict[str, dict] = {}
        self.companies: Dict[str, dict] = {"c0000000-0000-0000-0000-000000000001": {"id": "c0000000-0000-0000-0000-000000000001",
                                                                                     "name": "Brightside Example"}}
        self.notes: Dict[str, dict] = {}
        self.tasks: Dict[str, dict] = {}
        self.links: List[tuple] = []

    def add_person(self, pid: str, first: str, last: str, email: str, company: str = "") -> str:
        self.people[pid] = {"id": pid, "name": {"firstName": first, "lastName": last}, "emails": {"primaryEmail": email},
                            "createdAt": f"{TODAY}T08:00:00.000Z", **({"companyId": company} if company else {})}
        return pid

    def find_people(self, q: str, limit: int = 60) -> List[dict]:
        self._hit("find_people")
        return list(self.people.values())[:limit]

    def people_by_email(self, email: str) -> List[dict]:
        self._hit("people_by_email")
        return [p for p in self.people.values() if p["emails"]["primaryEmail"].lower() == email.lower()]

    def record(self, kind: str, one: str, rid: str) -> dict:
        self._hit("record")
        store = self.people if kind == "people" else self.companies
        if rid not in store:
            raise NotFound(f"no {one} {rid}")
        return store[rid]

    def _of(self, store: Dict[str, dict], kind: str, target: str, tid: str) -> List[dict]:
        ids = [rid for k, rid, t, i in self.links if k == kind and t == target and i == tid]
        return [store[i] for i in ids if i in store]

    def notes_of(self, target: str, tid: str) -> List[dict]:
        self._hit("notes_of")
        return self._of(self.notes, "noteTargets", target, tid)

    def tasks_of(self, target: str, tid: str) -> List[dict]:
        self._hit("tasks_of")
        return self._of(self.tasks, "taskTargets", target, tid)

    def create_note(self, title: str, markdown: str) -> str:
        self._hit("create_note")
        rid = f"n0000000-0000-0000-0000-{self._next():012d}"
        self.notes[rid] = {"id": rid, "title": title, "bodyV2": {"markdown": markdown}}
        return rid

    def create_task(self, title: str, markdown: str, due_at: str = "") -> str:
        self._hit("create_task")
        rid = f"t0000000-0000-0000-0000-{self._next():012d}"
        self.tasks[rid] = {"id": rid, "title": title, "bodyV2": {"markdown": markdown}, "dueAt": due_at, "status": "TODO"}
        return rid

    def link(self, kind: str, record_id: str, target: str, target_id: str) -> str:
        self._hit("link")
        self.links.append((kind, record_id, target, target_id))
        return f"l-{self._next()}"


class FakeChatwoot(_Base):
    base_url = "http://support.test"
    account_id = "1"

    def __init__(self, inboxes: tuple = (1,)) -> None:
        super().__init__()
        self._inboxes = list(inboxes)
        self.contacts: Dict[int, dict] = {}
        self.convs: Dict[int, dict] = {}
        self.msgs: Dict[int, List[dict]] = {}

    def add_contact(self, name: str, email: str) -> int:
        cid = self._next()
        self.contacts[cid] = {"id": cid, "name": name, "email": email}
        return cid

    def add_conversation(self, contact_id: int, inbox: int = 1, *, priority: Optional[str] = None, said: str = "") -> int:
        cid = self._next()
        c = self.contacts[contact_id]
        self.convs[cid] = {"id": cid, "inbox_id": inbox, "status": "open", "priority": priority, "contact_id": contact_id,
                           "meta": {"sender": {"name": c["name"], "email": c["email"]}}}
        self.msgs[cid] = [{"id": self._next(), "content": said, "private": False, "message_type": 0}] if said else []
        return cid

    def outgoing_to(self, email: str) -> List[dict]:
        ids = [c["id"] for c in self.convs.values() if self.contacts[c["contact_id"]]["email"] == email]
        return [m for i in ids for m in self.msgs[i] if m["message_type"] == 1 and m["private"] is False]

    def private_in(self, conv: int) -> List[dict]:
        return [m for m in self.msgs[conv] if m["private"] is True]

    def inboxes(self) -> List[dict]:
        self._hit("inboxes")
        return [{"id": i, "name": f"inbox {i}"} for i in self._inboxes]

    def find_contacts(self, email: str) -> List[dict]:
        self._hit("find_contacts")
        return [c for c in self.contacts.values() if c["email"].lower() == email.lower()]

    def contact_conversations(self, contact_id: int) -> List[dict]:
        self._hit("contact_conversations")
        return [c for c in self.convs.values() if c["contact_id"] == contact_id]

    def list_conversations(self, status: str = "open") -> List[dict]:
        self._hit("list_conversations")
        return [c for c in self.convs.values() if c["status"] == status]

    def conversation(self, cid: int) -> dict:
        self._hit("conversation")
        if cid not in self.convs:
            raise NotFound(f"no conversation {cid}")
        return self.convs[cid]

    PAGE = 20                                         # as Chatwoot: the latest 20, and the 20 before a message id with ``before``

    def messages(self, cid: int, before: Optional[int] = None) -> List[dict]:
        self._hit("messages")
        rows = [m for m in self.msgs.get(cid, []) if before is None or m["id"] < before]
        return list(rows[-self.PAGE:])

    def create_contact(self, *, name: str, email: str, inbox_id: int) -> tuple:
        self._hit("create_contact")
        cid = self.add_contact(name, email)
        return cid, f"src-{cid}"

    def contact_inbox_source(self, contact_id: int, inbox_id: int) -> str:
        self._hit("contact_inbox_source")
        return f"src-{contact_id}"

    def create_conversation(self, *, inbox_id: int, contact_id: int, source_id: str) -> int:
        self._hit("create_conversation")
        return self.add_conversation(contact_id, inbox_id)

    def send_message(self, cid: int, content: str) -> int:
        self._hit("send_message")
        mid = self._next()
        self.msgs[cid].append({"id": mid, "content": content, "private": False, "message_type": 1})
        return mid

    def add_private_note(self, cid: int, content: str) -> int:
        self._hit("add_private_note")
        mid = self._next()
        self.msgs[cid].append({"id": mid, "content": content, "private": True, "message_type": 1})
        return mid


def _match(doc: dict, f: list) -> bool:
    if len(f) == 4:                                   # a child table: [child doctype, field, op, value]
        _, field, op, value = f
        return any(_match(row, [field, op, value]) for row in doc.get("links") or [])
    field, op, value = f
    v = doc.get(field)
    if op == "=":
        return v == value
    if op == ">":
        return v is not None and v > value
    if op == "<":
        return v is not None and str(v) < str(value)
    if op == "not in":
        return v not in value
    raise AssertionError(f"unsupported filter {f}")


class FakeErp(_Base):
    base_url = "http://erp.test"

    def __init__(self) -> None:
        super().__init__()
        self.docs: Dict[tuple, dict] = {}
        self.comments_: List[dict] = []

    def put(self, doctype: str, name: str, **fields: Any) -> dict:
        self.docs[(doctype, name)] = {"name": name, "doctype": doctype, **fields}
        return self.docs[(doctype, name)]

    def read_list(self, doctype: str, fields: list, filters: list, limit: int = 20) -> List[dict]:
        self._hit("read_list")
        rows = [d for (t, _), d in self.docs.items() if t == doctype and all(_match(d, f) for f in filters)]
        return rows[:limit] if limit else rows

    def document(self, doctype: str, name: str) -> dict:
        self._hit("document")
        if (doctype, name) not in self.docs:
            raise NotFound(f"no {doctype} {name}")
        return self.docs[(doctype, name)]

    def comments(self, doctype: str, name: str) -> List[dict]:
        self._hit("comments")
        return [c for c in self.comments_ if c["reference_doctype"] == doctype and c["reference_name"] == name]

    def add_comment(self, doctype: str, name: str, text: str, footer: str) -> str:
        self._hit("add_comment")
        made = f"C-{self._next()}"
        self.comments_.append({"name": made, "reference_doctype": doctype, "reference_name": name, "content": f"{text}<br>— {footer}"})
        return made

    def create_draft_purchase_order(self, *, supplier: str, schedule_date: str, items: list, company: str = "") -> str:
        self._hit("create_draft_purchase_order")
        made = f"PUR-ORD-{self._next()}"
        self.put("Purchase Order", made, supplier=supplier, schedule_date=schedule_date, docstatus=0,
                 items=[{"item_code": i["item_code"], "qty": i["qty"]} for i in items])
        return made


class FakeLago(_Base):
    base_url = "http://billing.test"

    def __init__(self) -> None:
        super().__init__()
        self.invoices: Dict[str, dict] = {}

    def overdue_invoices(self, *, limit: int = 50) -> List[dict]:
        self._hit("overdue_invoices")
        return [i for i in self.invoices.values() if i.get("payment_overdue")][:limit]

    def invoice(self, lago_id: str) -> dict:
        self._hit("invoice")
        if lago_id not in self.invoices:
            raise NotApplied("no such invoice")
        return self.invoices[lago_id]


class FakeListmonk(_Base):
    base_url = "http://lists.test"

    def __init__(self) -> None:
        super().__init__()
        self.subs: Dict[str, dict] = {}

    def subscriber(self, email: str) -> Optional[dict]:
        self._hit("subscriber")
        return self.subs.get(email.lower())


class World:
    """One synthetic business across the five applications, as ``seed.py`` makes it in the real ones."""

    def __init__(self) -> None:
        self.tw, self.cw, self.erp, self.lago, self.lm = FakeTwenty(), FakeChatwoot(), FakeErp(), FakeLago(), FakeListmonk()
        tw, cw, erp = self.tw, self.cw, self.erp
        self.dana = tw.add_person("d0000000-0000-0000-0000-000000000001", "Dana", "Lead", "dana.lead@example.invalid",
                                  "c0000000-0000-0000-0000-000000000001")
        self.blocked = tw.add_person("d0000000-0000-0000-0000-000000000002", "Blocked", "Lead", "blocked.lead@example.invalid")
        self.real = tw.add_person("d0000000-0000-0000-0000-000000000003", "Real", "Person", "someone@realcompany.com")
        tw.companies["c0000000-0000-0000-0000-000000000002"] = {"id": "c0000000-0000-0000-0000-000000000002", "name": "Northwind Studio"}
        self.northwind = "c0000000-0000-0000-0000-000000000002"
        self.pat = tw.add_person("d0000000-0000-0000-0000-000000000004", "Pat", "Northwind", "pat@northwind.invalid", self.northwind)
        self.lm.subs["blocked.lead@example.invalid"] = {"email": "blocked.lead@example.invalid", "status": "blocklisted", "lists": []}
        self.lm.subs["dana.lead@example.invalid"] = {"email": "dana.lead@example.invalid", "status": "enabled",
                                                     "lists": [{"subscription_status": "confirmed"}]}
        for item in ("WIDGET", "GASKET"):
            erp.put("Item", item)
        erp.put("Supplier", "Quartz Tooling")
        for cust, email in (("Harbor Supplies", "billing@harbor.invalid"), ("Northwind Studio", "pat@northwind.invalid")):
            erp.put("Customer", cust, customer_name=cust)
            erp.put("Contact", f"{cust}-contact", email_id=email, links=[{"link_doctype": "Customer", "link_name": cust}])
        self.invoice = "ACC-SINV-2026-00001"
        erp.put("Sales Invoice", self.invoice, customer="Harbor Supplies", docstatus=1, outstanding_amount=1250.0, grand_total=1250.0,
                currency="USD", due_date="2026-11-01", status="Overdue")
        self.order = "SAL-ORD-2026-00001"
        erp.put("Sales Order", self.order, customer="Northwind Studio", docstatus=1, status="To Deliver and Bill", delivery_date="2026-12-01",
                grand_total=480.0, currency="USD", items=[{"item_code": "GASKET", "qty": 40}])
        harbor = cw.add_contact("Harbor Supplies", "billing@harbor.invalid")
        cw.add_conversation(harbor, said="Where is the statement?")
        pat = cw.add_contact("Pat Northwind", "pat@northwind.invalid")
        self.urgent = cw.add_conversation(pat, priority="urgent", said="The gaskets arrived broken; we need replacements this week.")
        self.lago.invoices["l-1"] = {"lago_id": "l-1", "number": "LAGO-1", "payment_overdue": True, "currency": "USD", "total_amount_cents": 9900,
                                     "payment_due_date": "2026-11-15",
                                     "customer": {"lago_id": "lc-1", "name": "Harbor Supplies", "email": "billing@harbor.invalid"}}

    def clients(self) -> Dict[str, Any]:
        return {"twenty": self.tw, "chatwoot": self.cw, "erpnext": self.erp, "lago": self.lago, "listmonk": self.lm}

    def writers(self) -> Dict[str, Any]:
        from agentic_os.governed_writes.workflow_actions import AppSet
        out: Dict[str, Any] = {"twenty": self.tw, "chatwoot": self.cw, "erpnext": self.erp}
        out["workflows"] = AppSet(out)
        return out
