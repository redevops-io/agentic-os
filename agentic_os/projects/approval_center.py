"""One list of what waits for a person, whoever proposed it, as cards; and one way to decide.

It holds no approvals of its own. A governed write is decided by ``GovernedWrites.decide`` (the Mission Runtime's gate);
a product action by the same ``products.approvals`` functions the product routes call, so the product still verifies a
tenant-bound, single-use token and keeps its own mandatory gate and read-back. Who may decide is the rule the routes
apply: not an agent, not a requester whose tenant has an approver, and a tenant credential needs the route's permission
among its tenant's refs and, for a product, the product granted to its tenant.

The one thing kept here is who proposed a product record (``Proposals``): Projects knows which agent made the proposal
and the products do not all record it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote

from agentic_os.products.principal import SEPARATED, may_decide

WRITES = "writes"
#: what a tenant credential needs among its tenant's policy_refs: the same permissions the decision routes require
WRITE_PERMISSION, PRODUCT_PERMISSION = "writes:decide", "projects:write"
_APPS = {"erpnext": "ERPNext", "chatwoot": "Support (Chatwoot)", "twenty": "CRM (Twenty)", "postiz": "Social (Postiz)",
         "vibexgen": "VibeXGen", "market-radar": "Market Radar", "apps": "Applications", "workflows": "Workflows"}
_PUBLIC_URL = {"erpnext": "ERPNEXT_PUBLIC_URL", "chatwoot": "CHATWOOT_PUBLIC_URL", "twenty": "TWENTY_PUBLIC_URL"}


#: how a screen marks a name an agent chose for itself (an OAuth client's ``client_name`` from dynamic registration)
SELF_CHOSEN = "self-chosen name"
_SELF_CHOSEN_LIMIT = 48


def self_chosen(name: Any, recorded: str) -> str:
    """A name an agent gave itself, as a card or a record shows it: quoted on one line, marked as the agent's own choice and followed by
    the id this deployment recorded for it. So it reads as neither the owner, a person nor another agent, whatever the agent wrote;
    "" when it gave no name (the id is shown alone)."""
    from agentic_os.quoting import one_line, quoted  # noqa: PLC0415
    if not one_line(name, _SELF_CHOSEN_LIMIT).strip():
        return ""
    return f"{quoted(name, _SELF_CHOSEN_LIMIT)} ({SELF_CHOSEN}, {one_line(recorded, 200)})"


class DecisionRefused(Exception):
    def __init__(self, status: int, detail: str, code: str = "") -> None:
        super().__init__(detail)
        self.status, self.detail, self.code = status, detail, code


@dataclass(frozen=True)
class Person:
    principal: str

    @property
    def role(self) -> str:
        return self.principal.partition(":")[0]

    @property
    def tenant(self) -> Optional[str]:
        """The one tenant this person is limited to, or None (the operator, the admin, a single owner)."""
        role, _, tenant = self.principal.partition(":")
        return tenant if role in ("approver", "requester") and tenant else None

    def refusal(self, permission: str) -> str:
        """Why this person may not decide something needing ``permission``; empty when they may."""
        if not may_decide(self.principal):
            return SEPARATED
        if self.tenant is None:
            return ""
        from agentic_os.mission.control_auth import ConfigError, tenant_limits  # noqa: PLC0415
        try:
            refs = tenant_limits(self.tenant)[0]
        except ConfigError:
            refs = []
        return "" if any(fnmatchcase(permission, r) for r in refs) else f"your tenant {self.tenant} is not granted {permission}"


@dataclass
class Card:
    source: str                                      # "writes", or a product id
    id: str
    title: str
    application: str
    state: str
    state_words: str
    tenant: str = ""
    requested_by: str = ""
    requester_label: str = ""
    changes: List[Tuple[str, str]] = field(default_factory=list)
    tables: List[Dict[str, Any]] = field(default_factory=list)       # {title, columns, rows}
    affected: List[Dict[str, str]] = field(default_factory=list)     # {label, url?}
    created_at: Any = None
    expires_at: Any = None
    expiry_note: str = ""
    digest: str = ""                                 # what a decision must name
    attestation: str = ""                            # a statement the approver must tick to approve ("" = none)
    decisions: List[str] = field(default_factory=list)               # what THIS person may do now
    blocked: str = ""                                # why a decision is not offered although one is awaited
    waiting: bool = False
    outcome: List[Tuple[str, str]] = field(default_factory=list)
    native: List[Dict[str, str]] = field(default_factory=list)       # {label, url}
    native_note: str = ""
    technical: str = ""                              # the exact thing being approved, shown folded under the explanation
    running: bool = False                            # approved and being performed as a job: the view refreshes until it ends
    requires_dismissal: bool = False                 # nobody can approve it (its agent was disconnected, or its authority ended): reject is all there is
    dismissal_reason: str = ""                       # said plainly, for the person

    @property
    def ref(self) -> str:
        return f"{self.source}/{self.id}"

    @property
    def item_id(self) -> str:
        """This approval's identifier on every surface that lists it as an item (Today, Attention, the priorities, the dashboards) and in a URL:
        ONE path segment with nothing a path treats specially, ``approval:<source>:<id>`` (the UI's own ``source:id`` form behind a prefix).
        ``ref`` (``source/id``) is for the approval pages' routes; it holds a ``/``, which a client sends as ``%2F`` and a server decodes before it
        routes, so it can never be one segment. It is derived from the source and the id alone, so it is the same after a restart, and two approvals
        never share it. A source or id with a character outside ``[A-Za-z0-9._-]`` (none today) gets ``approval:x<digest>`` instead, still one segment."""
        if _SAFE_PART.fullmatch(self.source) and _SAFE_PART.fullmatch(self.id):
            return f"approval:{self.source}:{self.id}"
        return "approval:x" + hashlib.sha256(f"{self.source}\0{self.id}".encode("utf-8")).hexdigest()[:32]


_SAFE_PART = re.compile(r"[A-Za-z0-9._-]{1,120}")


def find_by_item_id(cards: Any, item_id: str) -> Optional[Card]:
    """The card an item identifier names, among the cards the caller may see: the one inverse of ``Card.item_id``. None for anything else,
    whether it never existed, was decided, or is not this caller's: the answer is the same."""
    if not isinstance(item_id, str) or not item_id.startswith("approval:"):
        return None
    return next((c for c in cards if c.item_id == item_id), None)


class Proposals:
    """Which agent proposed a product record. ``path`` None = in memory only."""

    def __init__(self, path: "str | Path | None" = None) -> None:
        if path is not None:
            Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not Path(path).exists():
                os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path) if path is not None else ":memory:", check_same_thread=False, isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS proposals(product TEXT, record TEXT, agent TEXT, tenant TEXT, at REAL,"
                         " PRIMARY KEY(product, record))")

    def record(self, product: str, record_id: str, agent: str, tenant: str) -> None:
        with self._lock:                              # the first proposer stands: a replay or a later read changes nothing
            self._db.execute("INSERT OR IGNORE INTO proposals VALUES(?,?,?,?,?)", (product, record_id, agent, tenant, time.time()))

    def get(self, product: str, record_id: str) -> Optional[Tuple[str, str]]:
        with self._lock:
            row = self._db.execute("SELECT agent, tenant FROM proposals WHERE product=? AND record=?", (product, record_id)).fetchone()
        return None if row is None else (row[0], row[1])


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _web(url: str) -> str:
    """Only an http(s) address is ever made a link."""
    return url if re.match(r"^https?://[^\s\"'<>]+$", url or "") else ""


def app_link(app: str, kind: str, record: str) -> str:
    """The record in the application's own UI, where the deployment says what that UI's address is for a person (the
    address Projects itself uses is usually internal, so it is never used here)."""
    if app not in _PUBLIC_URL:                                   # no per-record address is known for it
        return ""
    base = _web(os.environ.get(_PUBLIC_URL[app], "").strip().rstrip("/"))
    if not base or not record:
        return ""
    if app == "erpnext":
        return f"{base}/app/{quote(kind.lower().replace(' ', '-'))}/{quote(record, safe='')}"
    if app == "chatwoot":
        account = os.environ.get("CHATWOOT_ACCOUNT_ID", "1").strip() or "1"
        return f"{base}/app/accounts/{quote(account)}/conversations/{quote(record, safe='')}"
    return f"{base}/object/{quote(kind)}/{quote(record, safe='')}"


_STATE_WORDS = {"pending": "Waiting for a decision", "deciding": "Being performed", "executed_verified": "Done and verified",
                "executed_unverified": "Written, but NOT verified: check the application", "no_change": "Nothing to change: it already held",
                "previewed": "Preview only: nothing was written", "failed": "Not performed", "rejected": "Rejected",
                "outcome_unknown": "OUTCOME UNKNOWN: check the application before asking again", "expired": "Expired without a decision",
                "withdrawn": "Withdrawn when its workflow was cancelled: nothing was changed",
                "AWAITING_APPROVAL": "Waiting for a decision", "APPROVED": "Approved, waiting to be executed", "EXECUTED": "Executed",
                "REJECTED": "Rejected", "FAILED": "Execution failed", "awaiting_approval": "Waiting for a decision"}


class ApprovalCenter:
    def __init__(self, *, writes: Any = None, hub: Any = None, proposals: Optional[Proposals] = None,
                 agent_label: Callable[[str], str] = lambda principal: "") -> None:
        self.writes, self.hub, self.agent_label = writes, hub, agent_label
        self.proposals = proposals or Proposals()

    def recorded_by(self, recorded: str, tenant: str) -> str:
        """Who last changed a record of ``tenant``, as a screen shows it: the agent's label as on a card (a self-chosen name is marked and
        carries the id), else the recorded id. A label known only for another tenant is not used. The record itself keeps the id."""
        try:
            import inspect  # noqa: PLC0415
            takes_tenant = "tenant" in inspect.signature(self.agent_label).parameters
        except (TypeError, ValueError):
            takes_tenant = False
        try:
            name = self.agent_label(recorded, tenant=tenant) if takes_tenant else self.agent_label(recorded)
            name = str(name or "").strip()
        except Exception:  # noqa: BLE001 - a name is decoration; its store failing must not hide the records
            name = ""
        return name or recorded

    def _reach(self, person: Person) -> Any:
        """Whose governed writes this person has (``GovernedWrites.reach``)."""
        return self.writes.reach(person.principal, person.tenant)

    # ── governed writes ──────────────────────────────────────────────────────────
    def _write_card(self, person: Person, v: Mapping[str, Any]) -> Card:
        app, action, inputs = v["app"], v["action"], v.get("inputs")
        card = Card(source=WRITES, id=v["request_id"], title=v["summary"], application=_APPS.get(app, app), state=v["state"],
                    state_words=_STATE_WORDS.get(v["state"], v["state"]), tenant=v["tenant"], requested_by=v["requested_by"],
                    requester_label=self.agent_label(v["requested_by"]), created_at=v["created_at"], expires_at=v["expires_at"],
                    waiting=v["state"] == "pending")
        if person.role == "requester":
            card.changes = [("Proposed values", "shown to those who can decide: sign in as an approver")]
        elif inputs is None:
            card.changes = [("Proposed values", "erased after the retention period; the ledger keeps their digest")]
        else:
            explained = bool((v.get("evidence") or {}).get("show"))
            for key, value in inputs.items():
                if (action, key) in (("apps.request_install", "definition"), ("workflows.request_steps", "steps")) and explained:
                    # the explanation below is the card; the definition itself, exactly as it will be installed, folds under it
                    card.technical = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False)
                elif key == "items" and isinstance(value, list):
                    columns = ["item_code", "qty", "rate"]
                    card.tables.append({"title": "Lines", "columns": columns,
                                        "rows": [[_text(line.get(c, "")) for c in columns] for line in value]})
                else:
                    card.changes.append((key.replace("_", " "), _text(value)))
        evidence = v.get("evidence") or {}
        card.changes += [(str(k), _text(val)) for k, val in evidence.get("show", [])]
        if not card.waiting and v.get("attested"):
            card.changes.append(("The approver attested", _text(v["attested"])))
        card.affected = self._affected(app, action, inputs or {}, v)
        if v.get("job"):
            card.state_words, card.running = "Running: this takes a few minutes", True
            card.changes.append(("Job", f"{v['job']['job_id']} (running; its state is shown here until it ends)"))
        if card.waiting:
            if v.get("note"):                   # asked again for a decision it already had (an approval from before an update)
                card.changes.insert(0, ("Note", _text(v["note"])))
            card.digest = v.get("digest", "")
            card.attestation = str(evidence.get("attestation", ""))
            authorization = v.get("authorization") or {}
            why = person.refusal(WRITE_PERMISSION) or ("a requester does not decide changes" if person.role == "requester" else "")
            if authorization.get("verdict") == "denied":
                card.decisions, card.blocked = ([] if why else ["reject"]), why or f"It cannot be approved: {authorization.get('reason', '')}"
                if card.decisions:
                    gone = str(authorization.get("reason", ""))
                    card.requires_dismissal = True
                    card.dismissal_reason = ("this agent was disconnected; you can only dismiss this" if "revoked" in gone
                                             else f"{gone.rstrip('.')}; you can only dismiss this" if gone else "it cannot be approved; you can only dismiss this")
            else:
                card.decisions, card.blocked = ([] if why else ["approve", "reject"]), why
        else:
            executed = {True: "yes", False: "no", None: "unknown"}[v.get("executed")]
            card.outcome = [(k, val) for k, val in (("Result", card.state_words), ("Decided by", v.get("decided_by", "")),
                            ("Application changed", executed), ("Verified by reading it back", "yes" if v.get("verified") else "no"),
                            ("Record", v.get("record", "")), ("Read-back", v.get("read_back", "")), ("Note", v.get("note", ""))) if val]
        card.native_note = ("ERPNext has no approval step for this proposal; decide it here. A draft purchase order is then "
                            "submitted in ERPNext, by a person." if action == "erp.request_draft_purchase_order"
                            else f"{_APPS.get(app, app)} has no approval step for this; decide it here.")
        card.native = [{"label": f"Open in {card.application}", "url": a["url"]} for a in card.affected if a.get("url")][:3]
        return card

    @staticmethod
    def _affected(app: str, action: str, inputs: Mapping[str, Any], v: Mapping[str, Any]) -> List[Dict[str, str]]:
        made = v.get("record", "")
        out: List[Dict[str, str]] = []

        def add(label: str, kind: str = "", record: str = "") -> None:
            url = app_link(app, kind, record) if record else ""
            out.append({"label": label, **({"url": url} if url else {})})
        if action == "economics.request_payment_correction":
            if inputs:
                add(f"Payment Entry {inputs['payment_entry']} (is cancelled by this, and kept)", "Payment Entry", str(inputs["payment_entry"]))
                add(f"Bank reference {inputs['reference']}")
            if made:
                add(f"Payment Entry {made} (its replacement)", "Payment Entry", made)
        elif action == "social.request_post":
            if inputs:
                add(f"Channel {inputs['channel_id']}")
                if inputs.get("asset"):
                    add(f"Media file {inputs['asset']}")
            if made:
                add(f"Post {made} (created)")
        elif action == "erp.request_comment" and inputs:
            add(f"{inputs['doctype']} {inputs['name']}", inputs["doctype"], inputs["name"])
            if made:
                add(f"Comment {made} (created)")
        elif action == "erp.request_draft_purchase_order":
            if inputs:
                add(f"Supplier {inputs['supplier']}", "Supplier", inputs["supplier"])
            if made:
                add(f"Purchase Order {made} (draft, created)", "Purchase Order", made)
        elif action == "support.request_private_note" and inputs:
            add(f"Conversation {inputs['conversation_id']}", "conversation", str(inputs["conversation_id"]))
            if made:
                add(f"Private note {made} (created)")
        elif app == "twenty":
            kind = "company" if action == "crm.request_company" else "person"
            if inputs:
                add(f"CRM {kind} {inputs.get('domain') or inputs.get('email')}")
            if made:
                add(f"CRM {kind} record {made}", kind, made)
        return out or ([{"label": f"Record {made}"}] if made else [])

    # ── product actions ──────────────────────────────────────────────────────────
    def _product_allowed(self, person: Person, product_id: str) -> bool:
        if person.tenant is None:
            return True
        from agentic_os.agent_gateway.product_capabilities import tenant_has_product  # noqa: PLC0415
        return tenant_has_product(person.tenant, product_id)

    def _requested_by(self, card: Card, product_id: str, record_id: str, recorded: str) -> None:
        known = self.proposals.get(product_id, record_id)
        if known:
            card.requested_by, card.tenant = known
            card.requester_label = self.agent_label(known[0])
        else:
            card.requested_by = recorded or "not recorded by the product"

    def _sentinel_card(self, person: Person, spec: Any, a: Mapping[str, Any]) -> Card:
        from agentic_os.products import sentinel as sn  # noqa: PLC0415
        record = sn.approval_card(spec, a)
        rid, state = str(a.get("request_id", "")), str(a.get("state", ""))
        card = Card(source=spec.id, id=rid, title=record["title"], application=spec.display_name, state=state,
                    state_words=_STATE_WORDS.get(state, state), created_at=a.get("created_at") or None,
                    expiry_note="Edge Sentinel sets no expiry; a changed action voids the approval")
        self._requested_by(card, spec.id, rid, "")
        card.changes = [("operation", str(a.get("capability", "")))] + [(k.replace("_", " "), _text(v)) for k, v in dict(a.get("params") or {}).items()]
        card.changes.append(("consequence", record["consequence"]))
        card.affected = [{"label": f"Case {a.get('case_id', '')}"}] + ([{"label": f"Address {sn.action_ip(a)}"}] if sn.action_ip(a) else [])
        card.waiting = state in ("AWAITING_APPROVAL", "APPROVED")
        if card.waiting:
            card.digest = record["digest"]
            why = person.refusal(PRODUCT_PERMISSION)
            card.blocked = why
            if not why:
                card.decisions = ["approve", "reject"] if state == "AWAITING_APPROVAL" else ["execute"]
        decision, receipt, check = a.get("decision") or {}, a.get("receipt") or {}, a.get("verification") or {}
        if decision or receipt or not card.waiting:
            card.outcome = [(k, v) for k, v in (("State", card.state_words), ("Decided by", _text(decision.get("actor"))),
                            ("Execution", _text(receipt.get("status"))), ("Receipt", _text(receipt.get("receipt_id"))),
                            ("Read-back", " ".join(x for x in (_text(check.get("state")), _text(check.get("detail"))) if x)
                             or (sn.read_back_text(a) if receipt else ""))) if v]
        url = _web(record["open"]["url"])
        card.native = [{"label": record["open"]["label"], "url": url}] if url else []
        card.native_note = f"{spec.display_name} can also decide this in its own interface." if url else ""
        return card

    def _qa_card(self, person: Person, spec: Any, r: Mapping[str, Any]) -> Card:
        from agentic_os.products import qa as qamod  # noqa: PLC0415
        record = qamod.approval_card(spec, r)
        rid, state = str(r.get("id", "")), str(r.get("state", ""))
        card = Card(source=spec.id, id=rid, title=record["title"], application=spec.display_name, state=state,
                    state_words=_STATE_WORDS.get(state, state), created_at=r.get("created_at") or None,
                    expiry_note="the product holds the run until it is decided; a changed estimate voids the approval")
        self._requested_by(card, spec.id, rid, _text(r.get("requested_by")))
        card.changes = [(k.replace("_", " "), _text(r.get(k))) for k in ("plan", "profile", "target_id") if r.get(k)]
        card.changes.append(("consequence", record["consequence"]))
        card.affected = [{"label": f"Test target {r.get('target_id', '')}"}]
        card.waiting = state == "awaiting_approval"
        if card.waiting:
            card.digest = record["digest"]
            card.blocked = person.refusal(PRODUCT_PERMISSION)
            card.decisions = [] if card.blocked else ["approve", "reject"]
        else:
            card.outcome = [("State", card.state_words)] + [(k, _text(r.get(k))) for k in ("outcome", "verdict") if r.get(k)]
        url = _web(record["open"]["url"])
        card.native = [{"label": record["open"]["label"], "url": url}] if url else []
        card.native_note = f"{spec.display_name} shows the run and its evidence." if url else ""
        return card

    def _product_cards(self, person: Person) -> Tuple[List[Card], List[str]]:
        from agentic_os.products.client import ProductError  # noqa: PLC0415
        cards, problems = [], []
        for spec in (self.hub.specs() if self.hub is not None else []):
            if not self._product_allowed(person, spec.id):
                continue
            try:
                if not self.hub.ready(spec.id):
                    problems.append(f"{spec.display_name} is unavailable; what waits there is not shown")
                    continue
                who = f"projects:{person.principal}"
                if spec.kind == "security":
                    for state, limit in (("AWAITING_APPROVAL", 50), ("APPROVED", 50), ("EXECUTED", 5), ("FAILED", 5), ("REJECTED", 5)):
                        for a in (self.hub.sentinel(spec.id).actions(state=state, limit=limit, actor=who).get("items") or []):
                            cards.append(self._sentinel_card(person, spec, self.hub.with_mode(spec.id, a)))
                elif spec.kind == "quality":
                    for r in (self.hub.qa(spec.id).runs(state="awaiting_approval", limit=50, actor=who).get("items") or []):
                        cards.append(self._qa_card(person, spec, r))
            except ProductError:
                problems.append(f"{spec.display_name} did not answer; what waits there is not shown")
        return cards, problems

    # ── the two things a person does ─────────────────────────────────────────────
    def listing(self, person: Person, *, recent: int = 20) -> Dict[str, Any]:
        waiting, done, problems = [], [], []
        if self.writes is not None:
            for v in self.writes.list(tenant=self._reach(person), limit=200, for_approver=person.role != "requester"):
                (waiting if v["state"] == "pending" else done).append(self._write_card(person, v))
        product_cards, problems = self._product_cards(person)
        for c in product_cards:
            (waiting if c.waiting else done).append(c)
        return {"waiting": waiting, "recent": done[:recent], "problems": problems}

    def card(self, person: Person, source: str, record_id: str) -> Card:
        from agentic_os.products.client import ProductError  # noqa: PLC0415
        from agentic_os.products.schemas import ACTION_ID, RUN_ID  # noqa: PLC0415
        missing = DecisionRefused(404, "no such approval")
        if not re.match(r"^[A-Za-z0-9_.-]{1,128}$", record_id):
            raise missing
        if source == WRITES:
            if self.writes is None:
                raise missing
            from agentic_os.governed_writes.service import WriteError  # noqa: PLC0415
            try:
                # as in the API: a requester sees what is proposed and its outcome; the exact values are for those who can decide
                return self._write_card(person, self.writes.get(record_id, tenant=self._reach(person), for_approver=person.role != "requester"))
            except WriteError:
                raise missing from None
        spec = next((s for s in (self.hub.specs() if self.hub is not None else []) if s.id == source), None)
        if spec is None or not self._product_allowed(person, spec.id):
            raise missing
        try:
            who = f"projects:{person.principal}"
            if spec.kind == "security" and re.match(ACTION_ID, record_id):
                return self._sentinel_card(person, spec, self.hub.with_mode(spec.id, self.hub.sentinel(spec.id).action(record_id, actor=who)))
            if spec.kind == "quality" and re.match(RUN_ID, record_id) and self.hub.ready(spec.id):
                return self._qa_card(person, spec, self.hub.qa(spec.id).run(record_id, actor=who))
        except ProductError as e:
            raise DecisionRefused(404 if e.status == 404 else 502, "the product did not answer for this record") from None
        raise missing

    def decide(self, person: Person, source: str, record_id: str, *, decision: str, digest: str, attested: bool = False) -> Card:
        card = self.card(person, source, record_id)                 # read fresh: another tenant's does not exist
        if decision not in card.decisions:
            if card.waiting and source == WRITES and getattr(self.writes, "record_refusal", None) is not None:
                self.writes.record_refusal(record_id, approver=person.principal, decision=decision,
                                           reason=card.dismissal_reason or card.blocked or "not offered")        # the attempt leaves a row
            raise DecisionRefused(403 if card.waiting else 409,
                                  card.blocked or (f"this cannot be decided that way now: it is {card.state_words.lower()}"),
                                  "requires_dismissal" if card.requires_dismissal else "")
        if not digest or digest != card.digest:
            raise DecisionRefused(409, "it changed since you reviewed it; review it again")
        if source == WRITES:
            from agentic_os.governed_writes.service import WriteError  # noqa: PLC0415
            try:
                from agentic_os.mission.principal import principal_of_signed_in  # noqa: PLC0415
                # ``person`` was resolved from this request's signed-in session by the approval pages
                reach = self._reach(person)
                self.writes.decide(record_id, approve=decision == "approve", digest=digest, approver=person.principal, tenant=reach, attested=attested,
                                   principal=principal_of_signed_in(person.principal, card.tenant if isinstance(reach, tuple) else reach,
                                                                    method="projects-sign-in"))
            except WriteError as e:
                raise DecisionRefused({"not_found": 404, "conflict": 409, "unavailable": 503}.get(e.code, 403), e.detail) from None
        else:
            from agentic_os.products import approvals  # noqa: PLC0415
            from agentic_os.products.client import ProductError  # noqa: PLC0415
            spec = next(s for s in self.hub.specs() if s.id == source)
            try:
                if spec.kind == "quality":
                    approvals.qa_approval(self.hub, source, record_id, approved=decision == "approve", estimate_digest=digest,
                                          rationale="", principal=person.principal)
                elif decision == "execute":
                    approvals.sentinel_execute(self.hub, source, record_id, digest=digest, principal=person.principal)
                else:
                    approvals.sentinel_decision(self.hub, source, record_id, approved=decision == "approve", digest=digest,
                                                rationale="", principal=person.principal)
            except ProductError as e:
                said = e.as_dict()
                raise DecisionRefused(e.status if e.status in (403, 404, 409) else 502,
                                      f"{spec.display_name} refused: {said.get('detail') or said.get('reason') or e.code}"[:400]) from None
        return self.card(person, source, record_id)


__all__ = ["ApprovalCenter", "Card", "Person", "Proposals", "DecisionRefused", "app_link", "WRITES"]
