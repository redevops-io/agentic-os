"""The writes themselves, one class per application.

The sensors in ``agentic_os.integrations`` are read-only and answer "nothing" when a call fails. A writer must not: a
failed lookup is never "not found". Every call raises one of two errors, and the difference decides what may happen next:

- :class:`NotApplied`: nothing was changed (the request never left, or the application refused it);
- :class:`OutcomeUnknown`: the request may have been carried out. It is never sent again.

Error texts name the status only. Response bodies and credentials are never repeated.
"""
from __future__ import annotations

import html
import json
from collections import abc as _abc
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional
from urllib.parse import quote


class NotApplied(Exception):
    """Nothing was changed. ``not_applied`` lets the Mission Runtime release what it reserved."""
    not_applied = True


class OutcomeUnknown(Exception):
    """The application may have made the change. Someone has to look; it is not repeated."""


class _Http:
    base_url: str
    timeout: float = 15.0
    transport: Any = None                       # test seam: an httpx transport

    def _headers(self) -> Dict[str, str]:       # pragma: no cover - every subclass defines it
        raise NotImplementedError

    def _call(self, method: str, path: str, *, params: Optional[dict] = None, body: Optional[dict] = None) -> Any:
        import httpx  # noqa: PLC0415
        writing = method != "GET"
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                r = client.request(method, f"{self.base_url}{path}", params=params, json=body, headers=self._headers())
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
            raise NotApplied(f"the application could not be reached ({type(e).__name__})") from None
        except Exception as e:  # noqa: BLE001
            kind = OutcomeUnknown if writing else NotApplied
            raise kind(f"no usable answer from the application ({type(e).__name__})") from None
        if r.status_code == 404:
            raise NotFound("the application has no such record")
        if 400 <= r.status_code < 500 and r.status_code != 408:
            raise NotApplied(f"the application refused the request (HTTP {r.status_code})")
        if not 200 <= r.status_code < 300:
            raise (OutcomeUnknown if writing else NotApplied)(f"the application answered HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise (OutcomeUnknown if writing else NotApplied)("the application's answer could not be read") from None


class NotFound(NotApplied):
    pass


# ── ERPNext: accounting and procurement ──────────────────────────────────────────
#: what an agent may look up and comment on: the doctype and the fields shown for it
ERP_DOCTYPES: Dict[str, tuple] = {
    "Sales Invoice": ("name", "customer", "status", "docstatus", "posting_date", "due_date", "grand_total", "outstanding_amount", "currency"),
    "Purchase Invoice": ("name", "supplier", "status", "docstatus", "posting_date", "due_date", "grand_total", "outstanding_amount", "currency"),
    "Sales Order": ("name", "customer", "status", "docstatus", "transaction_date", "delivery_date", "grand_total", "currency"),
    "Purchase Order": ("name", "supplier", "status", "docstatus", "transaction_date", "schedule_date", "grand_total", "currency"),
    "Quotation": ("name", "party_name", "status", "docstatus", "transaction_date", "valid_till", "grand_total", "currency"),
    "Customer": ("name", "customer_name", "customer_group", "territory", "disabled"),
    "Supplier": ("name", "supplier_name", "supplier_group", "disabled"),
    "Item": ("name", "item_code", "item_name", "item_group", "stock_uom", "disabled"),
}


@dataclass
class ErpnextWriter(_Http):
    base_url: str
    api_key: str
    api_secret: str
    timeout: float = 15.0
    transport: Any = None

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"token {self.api_key}:{self.api_secret}", "Content-Type": "application/json", "Accept": "application/json"}

    @staticmethod
    def _path(doctype: str, name: str = "") -> str:
        return f"/api/resource/{quote(doctype, safe='')}" + (f"/{quote(name, safe='')}" if name else "")

    def find(self, doctype: str, *, name_contains: str = "", status: str = "", limit: int = 20) -> List[dict]:
        filters: list = []
        if name_contains:
            filters.append(["name", "like", f"%{name_contains}%"])
        if status:
            filters.append(["status", "=", status])
        params = {"fields": json.dumps(list(ERP_DOCTYPES[doctype])), "limit_page_length": str(limit), "order_by": "modified desc"}
        if filters:
            params["filters"] = json.dumps(filters)
        return list(self._call("GET", self._path(doctype), params=params).get("data") or [])

    def document(self, doctype: str, name: str) -> dict:
        data = self._call("GET", self._path(doctype, name)).get("data")
        if not isinstance(data, dict):
            raise NotApplied("the application's answer had no document")
        return data

    def comments(self, doctype: str, name: str) -> List[dict]:
        params = {"fields": json.dumps(["name", "content", "creation"]), "limit_page_length": "100", "order_by": "creation desc",
                  "filters": json.dumps([["reference_doctype", "=", doctype], ["reference_name", "=", name], ["comment_type", "=", "Comment"]])}
        return list(self._call("GET", self._path("Comment"), params=params).get("data") or [])

    def add_comment(self, doctype: str, name: str, text: str, footer: str) -> str:
        content = f"<p>{html.escape(text)}</p><p><em>{html.escape(footer)}</em></p>"
        data = self._call("POST", self._path("Comment"), body={"comment_type": "Comment", "reference_doctype": doctype,
                                                              "reference_name": name, "content": content}).get("data") or {}
        if not data.get("name"):
            raise OutcomeUnknown("the application did not say what it created")
        return str(data["name"])

    def read_list(self, doctype: str, fields: List[str], filters: Optional[list] = None, limit: int = 0) -> List[dict]:
        """A strict read for ``agentic_os.economics``: it RAISES when the collection cannot be read, so unreadable is never
        mistaken for empty."""
        from agentic_os.integrations.erpnext import ErpnextClient  # noqa: PLC0415
        params = {"fields": json.dumps(list(fields)), "limit_page_length": str(limit)}
        if filters:
            params["filters"] = json.dumps(filters)
        if doctype in ErpnextClient.CHILD_PARENT:         # ERPNext will not give a child table's columns without its parent
            params["parent"] = ErpnextClient.CHILD_PARENT[doctype]
        data = self._call("GET", self._path(doctype), params=params).get("data")
        if not isinstance(data, list):
            raise NotApplied(f"the application's list of {doctype} could not be read")
        return data

    # ── only for the payment correction (payment_correction.py): cancel, and an amendment that is drafted, then submitted ──
    def cancel(self, doctype: str, name: str) -> None:
        self._call("POST", "/api/method/frappe.client.cancel", body={"doctype": doctype, "name": name})

    def add_lineage_note(self, doctype: str, name: str, text: str, footer: str) -> None:
        """A comment on a voucher, through Frappe's own comment method: it asks only for access to that voucher, so an
        accounts-only API user can write it (creating a Comment record directly needs more). Signed as that user."""
        user = self._call("GET", "/api/method/frappe.auth.get_logged_user").get("message")
        if not user:
            raise NotApplied("the application did not say which user this is")
        self._call("POST", "/api/method/frappe.desk.form.utils.add_comment", body={
            "reference_doctype": doctype, "reference_name": name, "comment_email": str(user), "comment_by": str(user),
            "content": f"<p>{html.escape(text)}</p><p><em>{html.escape(footer)}</em></p>"})

    def create_draft(self, doctype: str, body: Mapping[str, Any]) -> str:
        data = self._call("POST", self._path(doctype), body={**body, "docstatus": 0}).get("data") or {}
        if not data.get("name"):
            raise OutcomeUnknown("the application did not say what it created")
        return str(data["name"])

    def submit(self, doctype: str, name: str) -> None:
        """Submit the draft as it stands now, so ERPNext runs its own submission rules."""
        self._call("POST", "/api/method/frappe.client.submit", body={"doc": json.dumps({**self.document(doctype, name), "doctype": doctype})})

    def create_draft_purchase_order(self, *, supplier: str, schedule_date: str, items: List[dict], company: str = "") -> str:
        """A DRAFT (``docstatus`` 0): it orders nothing and books nothing until a person submits it in ERPNext."""
        body: Dict[str, Any] = {"supplier": supplier, "schedule_date": schedule_date, "docstatus": 0,
                                "items": [{**{k: i[k] for k in ("item_code", "qty", "rate") if k in i}, "schedule_date": schedule_date}
                                          for i in items]}
        if company:
            body["company"] = company
        data = self._call("POST", self._path("Purchase Order"), body=body).get("data") or {}
        if not data.get("name"):
            raise OutcomeUnknown("the application did not say what it created")
        return str(data["name"])


# ── Chatwoot: support ────────────────────────────────────────────────────────────
@dataclass
class ChatwootWriter(_Http):
    base_url: str
    api_token: str
    account_id: str = "1"
    timeout: float = 15.0
    transport: Any = None

    def _headers(self) -> Dict[str, str]:
        return {"api_access_token": self.api_token, "Content-Type": "application/json"}

    def _acct(self) -> str:
        return f"/api/v1/accounts/{quote(str(self.account_id), safe='')}"

    def inboxes(self) -> List[dict]:
        out = self._call("GET", f"{self._acct()}/inboxes")
        return list((out.get("payload") if isinstance(out, dict) else None) or [])

    def list_conversations(self, *, status: str = "open", page: int = 1) -> List[dict]:
        out = self._call("GET", f"{self._acct()}/conversations", params={"status": status, "page": page})
        return list((out.get("data") or {}).get("payload") or [])

    def conversation(self, conversation_id: int) -> dict:
        return self._call("GET", f"{self._acct()}/conversations/{int(conversation_id)}")

    def messages(self, conversation_id: int, *, before: Optional[int] = None) -> List[dict]:
        """One page: the latest messages, or (``before``) the ones before that message id. ``workflow_actions.every_message`` reads them all."""
        params = {"before": str(int(before))} if before is not None else None
        out = self._call("GET", f"{self._acct()}/conversations/{int(conversation_id)}/messages", params=params)
        return list((out.get("payload") if isinstance(out, dict) else out) or [])

    # ── used by the workflow templates (agentic_os/workflows): a contact, its conversations, and one outgoing message ──
    def find_contacts(self, email: str) -> List[dict]:
        out = self._call("GET", f"{self._acct()}/contacts/search", params={"q": email})
        rows = list((out.get("payload") if isinstance(out, dict) else None) or [])
        return [c for c in rows if str(c.get("email") or "").lower() == email.lower()]

    def contact_conversations(self, contact_id: int) -> List[dict]:
        out = self._call("GET", f"{self._acct()}/contacts/{int(contact_id)}/conversations")
        return list((out.get("payload") if isinstance(out, dict) else None) or [])

    def create_contact(self, *, name: str, email: str, inbox_id: int) -> "tuple[int, str]":
        """A contact in this inbox: (contact id, the source id a conversation in the inbox is opened with)."""
        out = self._call("POST", f"{self._acct()}/contacts", body={"name": name, "email": email, "inbox_id": int(inbox_id)})
        payload = (out.get("payload") or {}) if isinstance(out, dict) else {}
        contact = payload.get("contact") or {}
        source = str((payload.get("contact_inbox") or {}).get("source_id") or "")
        if not isinstance(contact.get("id"), int):
            raise OutcomeUnknown("the application did not say what it created")
        if not source:
            source = next((str(ci.get("source_id")) for ci in contact.get("contact_inboxes") or []
                           if int((ci.get("inbox") or {}).get("id") or 0) == int(inbox_id) and ci.get("source_id")), "")
        return contact["id"], source

    def contact_inbox_source(self, contact_id: int, inbox_id: int) -> str:
        out = self._call("POST", f"{self._acct()}/contacts/{int(contact_id)}/contact_inboxes", body={"inbox_id": int(inbox_id)})
        source = str((out or {}).get("source_id") or "") if isinstance(out, dict) else ""
        if not source:
            raise OutcomeUnknown("the application did not say which inbox address it made")
        return source

    def create_conversation(self, *, inbox_id: int, contact_id: int, source_id: str) -> int:
        out = self._call("POST", f"{self._acct()}/conversations",
                         body={"source_id": source_id, "inbox_id": int(inbox_id), "contact_id": int(contact_id), "status": "open"})
        if not isinstance(out, dict) or not isinstance(out.get("id"), int):
            raise OutcomeUnknown("the application did not say what it created")
        return out["id"]

    def send_message(self, conversation_id: int, content: str) -> int:
        """An OUTGOING message the customer receives. Only the workflow templates call this, after a person approved exactly this text."""
        out = self._call("POST", f"{self._acct()}/conversations/{int(conversation_id)}/messages",
                         body={"content": content, "message_type": "outgoing", "private": False})
        if not isinstance(out, dict) or not isinstance(out.get("id"), int):
            raise OutcomeUnknown("the application did not say what it created")
        return out["id"]

    def add_private_note(self, conversation_id: int, content: str) -> int:
        """Internal only: ``private`` is always true here, so the customer never sees it. There is no public reply."""
        out = self._call("POST", f"{self._acct()}/conversations/{int(conversation_id)}/messages",
                         body={"content": content, "message_type": "outgoing", "private": True})
        if not isinstance(out, dict) or not isinstance(out.get("id"), int):
            raise OutcomeUnknown("the application did not say what it created")
        return out["id"]


# ── Twenty: CRM ──────────────────────────────────────────────────────────────────
@dataclass
class TwentyWriter(_Http):
    """``shadow`` (``TWENTY_WRITE_SHADOW_MODE``, on unless set to false) previews a write and creates nothing."""
    base_url: str
    api_key: str
    shadow: bool = True
    timeout: float = 15.0
    transport: Any = None

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def _list(self, kind: str, *, filter_: str = "", limit: int = 20) -> List[dict]:
        params: Dict[str, str] = {"limit": str(limit)}
        if filter_:
            params["filter"] = filter_
        return list((self._call("GET", f"/rest/{kind}", params=params).get("data") or {}).get(kind) or [])

    @staticmethod
    def _term(text: str) -> str:
        return "".join(c for c in text if c.isalnum() or c in " .-_@+")      # nothing that can extend the filter expression

    def find_companies(self, query: str = "", *, limit: int = 20) -> List[dict]:
        return self._list("companies", filter_=f"name[ilike]:%{self._term(query)}%" if query else "", limit=limit)

    def find_people(self, email: str = "", *, limit: int = 20) -> List[dict]:
        return self._list("people", filter_=f"emails.primaryEmail[ilike]:%{self._term(email)}%" if email else "", limit=limit)

    def companies_by_domain(self, host: str) -> List[dict]:
        from agentic_os.integrations.twenty_write import normalize_domain  # noqa: PLC0415
        rows = self._list("companies", filter_=f"domainName.primaryLinkUrl[ilike]:%{self._term(host)}%", limit=60)
        return [c for c in rows if normalize_domain(((c.get("domainName") or {}).get("primaryLinkUrl")) or "") == host]

    def people_by_email(self, email: str) -> List[dict]:
        rows = self._list("people", filter_=f"emails.primaryEmail[ilike]:{self._term(email)}", limit=10)
        return [p for p in rows if str((p.get("emails") or {}).get("primaryEmail") or "").lower() == email.lower()]

    def record(self, kind: str, one: str, record_id: str) -> dict:
        data = (self._call("GET", f"/rest/{kind}/{quote(record_id, safe='')}").get("data") or {}).get(one)
        if not isinstance(data, dict):
            raise NotApplied("the application's answer had no record")
        return data

    def _create(self, kind: str, result_key: str, body: dict) -> str:
        made = (self._call("POST", f"/rest/{kind}", body=body).get("data") or {}).get(result_key) or {}
        if not made.get("id"):
            raise OutcomeUnknown("the application did not say what it created")
        return str(made["id"])

    def create_company(self, name: str, host: str) -> str:
        return self._create("companies", "createCompany", {"name": name, "domainName": {"primaryLinkUrl": host}})

    # ── used by the workflow templates: a note or a task on a person (or a company), and what is already on it ──
    def notes_of(self, target: str, target_id: str) -> List[dict]:
        return self._linked_depth("noteTargets", target, target_id, "note")

    def tasks_of(self, target: str, target_id: str) -> List[dict]:
        return self._linked_depth("taskTargets", target, target_id, "task")

    #: pages of 60 read, at most, for the notes or tasks of one record; more is refused rather than half-read
    MAX_PAGES = 50

    def _linked_depth(self, kind: str, target: str, target_id: str, inner: str) -> List[dict]:
        """EVERY note or task linked to one person or company, each with its body (``depth=1``), page by page (Twenty's cursor). A business
        key is looked for in all of them, so one beyond the first page is still found."""
        field = {"person": "targetPersonId", "company": "targetCompanyId"}[target]
        rows: List[dict] = []
        cursor = ""
        for _ in range(self.MAX_PAGES):
            params = {"limit": "60", "depth": "1", "filter": f"{field}[eq]:{self._term(target_id)}"}
            if cursor:
                params["starting_after"] = cursor
            out = self._call("GET", f"/rest/{kind}", params=params) or {}
            rows += list((out.get("data") or {}).get(kind) or [])
            info = out.get("pageInfo") or (out.get("data") or {}).get("pageInfo") or {}
            if not info.get("hasNextPage"):
                return [r.get(inner) or {} for r in rows if isinstance(r.get(inner), dict)]
            nxt = str(info.get("endCursor") or "")
            if not nxt or nxt == cursor:
                raise NotApplied(f"Twenty said there are more {kind} but not where they continue; nothing was written")
            cursor = nxt
        raise NotApplied(f"more {kind} on this record than can be checked for the business key; nothing was written")

    def create_note(self, title: str, markdown: str) -> str:
        return self._create("notes", "createNote", {"title": title, "bodyV2": {"markdown": markdown}})

    def create_task(self, title: str, markdown: str, due_at: str = "") -> str:
        body: Dict[str, Any] = {"title": title, "bodyV2": {"markdown": markdown}, "status": "TODO"}
        if due_at:
            body["dueAt"] = due_at
        return self._create("tasks", "createTask", body)

    def link(self, kind: str, record_id: str, target: str, target_id: str) -> str:
        """Link a note or task to a person or company (Twenty's ``noteTargets`` / ``taskTargets``)."""
        own = {"noteTargets": "noteId", "taskTargets": "taskId"}[kind]
        field = {"person": "targetPersonId", "company": "targetCompanyId"}[target]
        result = {"noteTargets": "createNoteTarget", "taskTargets": "createTaskTarget"}[kind]
        return self._create(kind, result, {own: record_id, field: target_id})

    def create_person(self, first: str, last: str, email: str, company_id: str = "") -> str:
        body: Dict[str, Any] = {"name": {"firstName": first, "lastName": last}, "emails": {"primaryEmail": email}}
        if company_id:
            body["companyId"] = company_id
        return self._create("people", "createPerson", body)


def writers_from_env() -> Dict[str, Any]:
    """The applications this deployment is connected to, from the same variables the sensors and dashboards read."""
    import os  # noqa: PLC0415
    from agentic_os.integrations.twenty_write import shadow_mode_enabled  # noqa: PLC0415
    env = lambda k, d="": os.environ.get(k, d).strip()  # noqa: E731
    out: Dict[str, Any] = {}
    if env("ERPNEXT_URL") and env("ERPNEXT_API_KEY") and env("ERPNEXT_API_SECRET"):
        out["erpnext"] = ErpnextWriter(env("ERPNEXT_URL").rstrip("/"), env("ERPNEXT_API_KEY"), env("ERPNEXT_API_SECRET"))
    if env("CHATWOOT_API_URL") and env("CHATWOOT_API_TOKEN"):
        out["chatwoot"] = ChatwootWriter(env("CHATWOOT_API_URL").rstrip("/"), env("CHATWOOT_API_TOKEN"), env("CHATWOOT_ACCOUNT_ID", "1") or "1")
    if env("TWENTY_BASE_URL") and env("TWENTY_API_KEY"):
        out["twenty"] = TwentyWriter(env("TWENTY_BASE_URL").rstrip("/"), env("TWENTY_API_KEY"), shadow=shadow_mode_enabled())
    from agentic_os.governed_writes.media import operators_from_env  # noqa: PLC0415 (it imports from this module)
    out.update(operators_from_env())
    from agentic_os.governed_writes.market import operators_from_env as market_operators  # noqa: PLC0415
    out.update(market_operators())
    return out


#: the apps a person connects (agentic_os/app_connections.py) that the governed writes can write to
CONNECTED_APPS = ("erpnext", "chatwoot", "twenty")


def writer_from_fields(app: str, fields: Mapping[str, str]) -> Any:
    """A writer from the fields of an app connection the person made and the app accepted (``AppConnections.fields``), or None.
    The address rule of the connection applies here too: HTTPS, or plain HTTP to this computer only."""
    from agentic_os.app_connections import address_problem  # noqa: PLC0415
    base = str(fields.get("base_url") or "").strip().rstrip("/")
    if not base or address_problem(base):
        return None
    if app == "erpnext" and fields.get("api_key") and fields.get("api_secret"):
        return ErpnextWriter(base, str(fields["api_key"]), str(fields["api_secret"]))
    if app == "chatwoot" and fields.get("api_token"):
        # the account the person connected, and no other: an account id that is missing or not a number is not a connection (never account 1)
        account = str(fields.get("account_id") or "").strip()
        if not (account.isascii() and account.isdigit() and int(account) > 0):
            return None
        return ChatwootWriter(base, str(fields["api_token"]), account)
    if app == "twenty" and fields.get("api_key"):
        # a person connected this app and approves every write: it writes, unless the deployment asks for previews explicitly
        import os  # noqa: PLC0415
        shadow = os.environ.get("TWENTY_WRITE_SHADOW_MODE", "").strip().lower() in ("1", "true", "yes")
        return TwentyWriter(base, str(fields["api_key"]), shadow=shadow)
    return None


class ConnectedWriters(_abc.Mapping):
    """The writers of the governed writes service: what the deployment configured (``static``, from its environment) and, over it, the
    apps the person connected in the app (``connections()``: an ``AppConnections``, read at the moment of use, never copied).

    ``live`` tells ``GovernedWrites`` to keep this mapping rather than a copy: an app connected, checked again or disconnected while
    the service runs is what the next proposal, decision and write see. A connection whose stored credential cannot be read counts as
    not connected (it fails closed: nothing is written through it). Built per use and kept for ``ttl_s`` at most; a change of a
    connection clears what was kept at once."""

    live = True

    def __init__(self, static: Mapping[str, Any], connections: Callable[[], Any], *, ttl_s: float = 5.0,
                 clock: Optional[Callable[[], float]] = None) -> None:
        import threading  # noqa: PLC0415
        import time  # noqa: PLC0415
        self._static, self._connections, self._ttl = dict(static), connections, float(ttl_s)
        self._clock = clock or time.monotonic
        self._lock, self._kept, self._at, self._listening = threading.Lock(), None, 0.0, None

    def _current(self) -> Dict[str, Any]:
        with self._lock:
            if self._kept is not None and self._clock() - self._at < self._ttl:
                return self._kept
            out = dict(self._static)
            conns = None
            try:
                conns = self._connections()
            except Exception:  # noqa: BLE001 - no connections service: what the deployment configured
                conns = None
            if conns is not None:
                if self._listening is not conns and hasattr(conns, "add_listener"):
                    conns.add_listener(self.forget)
                    self._listening = conns
                for app in CONNECTED_APPS:
                    try:
                        fields = conns.fields(app) if conns.has(app) else None
                    except Exception:  # noqa: BLE001 - unreadable is not connected
                        fields = None
                    made = writer_from_fields(app, fields) if fields else None
                    if made is not None:
                        out[app] = made
                    elif fields:                  # the person connected it, and that connection cannot be used as stored (for example Chatwoot
                        out.pop(app, None)        # without its account id): never fall back to the deployment's own connection silently
            if any(app in out for app in CONNECTED_APPS):
                from agentic_os.governed_writes.workflow_actions import AppSet  # noqa: PLC0415 - the grouped request reads this same map
                out["workflows"] = AppSet(out)
            self._kept, self._at = out, self._clock()
            return out

    def forget(self, *_: Any) -> None:
        with self._lock:
            self._kept = None

    def __getitem__(self, app: str) -> Any:
        return self._current()[app]

    def __iter__(self):
        return iter(self._current())

    def __len__(self) -> int:
        return len(self._current())

    def __contains__(self, app: object) -> bool:
        return app in self._current()


__all__ = ["NotApplied", "OutcomeUnknown", "NotFound", "ErpnextWriter", "ChatwootWriter", "TwentyWriter", "ERP_DOCTYPES",
           "writers_from_env", "writer_from_fields", "ConnectedWriters", "CONNECTED_APPS"]
