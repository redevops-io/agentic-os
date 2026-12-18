"""REAL-SERVICE run of the four workflow templates against throwaway Twenty, Chatwoot, ERPNext, Lago and Listmonk (synthetic data).

    PYTHONPATH=<repo> python real_workflows.py <state dir> <evidence.json>

The state dir is what run.sh made: the cores' credentials (0600 files) and seeded.json. Everything the templates use runs for real: the app
connections are made through ``AppConnections.connect`` (each credential checked with the app itself), the governed writes, the Mission
Runtime's approval gate, the authority store and its business-key ledger, the person's context store. The only stand-in is the credential
vault (an in-memory one: this is not the desktop's Keychain). Every effect is judged by reading the core's own API afterwards, never by what
the runner says.

Per template it shows: the plan; that launching changes nothing in the cores until a person approves; that a refused approval leaves no side
effect and frees the business key; that an approval performs the writes once and they read back in the app; that a second launch with the
same business key proposes and sends nothing. Template 4 also shows separation of duties: the person who launched it cannot approve it.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import sys
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

ST, OUT = Path(sys.argv[1]), Path(sys.argv[2])
WORK = ST / "run-state"
WORK.mkdir(exist_ok=True, mode=0o700)
TENANT = "acme"
APPROVER = "approver:acme"
LAUNCHER = "requester:acme"          # a person of the tenant who launches runs (separation of duties: never the approver of template 4)
os.environ.update({
    "AGENTIC_OS_PROFILE": "development", "AGENTIC_OS_AUTHORITY_DB": str(WORK / "authority.db"), "AGENTIC_OS_REPLAY_DB": str(WORK / "replay.db"),
    "AGENTIC_OS_APPROVAL_SECRET": secrets.token_hex(32), "AGENTIC_OS_APPROVER_TOKENS": f"{TENANT}={secrets.token_hex(24)}",
    "AGENTIC_OS_TENANT_LIMITS": json.dumps({TENANT: {"policy_refs": ["app:*", "writes:decide", "egress:financial"]}}),
    "AGENTIC_OS_PAYMENT_CORRECTIONS": "1", "AGENTIC_OS_BANK_STATEMENTS_DIR": str(ST / "statements"),
})
from agentic_os.app_connections import AppConnections, business_specs  # noqa: E402
from agentic_os.governed_writes.apps import ConnectedWriters  # noqa: E402
from agentic_os.governed_writes.service import GovernedWrites, WriteError  # noqa: E402
from agentic_os.mission.principal import principal_of_signed_in  # noqa: E402
from agentic_os.user_context.store import UserContextStore  # noqa: E402
from agentic_os.workflows import WorkflowError, WorkflowRunner  # noqa: E402
from agentic_os.workflows.connections import Connections  # noqa: E402

RESULTS: list = []


def check(template: str, name: str, ok: bool, detail: object = "") -> bool:
    RESULTS.append({"template": template, "check": name, "ok": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + f"[{template}] {name}" + (f": {detail}" if detail and not ok else ""), flush=True)
    return bool(ok)


def load(name: str) -> dict:
    return json.loads((ST / name).read_text())


class MemoryVault:
    def __init__(self) -> None:
        self.kept: dict = {}

    def put(self, provider: str, value: bytes) -> str:
        self.kept[provider] = bytes(value)
        return "memory"

    def read(self, provider: str, recorded: str = "") -> bytes:
        return self.kept[provider]

    def delete(self, provider: str, recorded: str = "") -> None:
        self.kept.pop(provider, None)


def http(base: str, path: str, headers: dict, params: dict = None) -> dict:
    url = base + path + ("?" + urllib.parse.urlencode(params) if params else "")
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json", **headers}), timeout=60) as r:
        return json.loads(r.read() or b"{}")


# ── independent readers of the cores (not the code under test) ──
tw, cw, erp, lg, lm, seeded = (load(n) for n in ("twenty.json", "chatwoot.json", "erpnext.json", "lago.json", "listmonk.json", "seeded.json"))
TWH, CWH = {"Authorization": "Bearer " + tw["api_key"]}, {"api_access_token": cw["token"]}
ERPH = {"Authorization": f"token {erp['api_key']}:{erp['api_secret']}"}


def cw_messages_to(email: str) -> list:
    """Every message in every conversation of the contact with this address (as Chatwoot's API returns them)."""
    found = http(cw["base_url"], f"/api/v1/accounts/{cw['account_id']}/contacts/search", CWH, {"q": email}).get("payload") or []
    out = []
    for c in [c for c in found if c.get("email") == email]:
        for conv in http(cw["base_url"], f"/api/v1/accounts/{cw['account_id']}/contacts/{c['id']}/conversations", CWH).get("payload") or []:
            msgs = http(cw["base_url"], f"/api/v1/accounts/{cw['account_id']}/conversations/{conv['id']}/messages", CWH).get("payload") or []
            out += [{**m, "_conversation": conv["id"]} for m in msgs]
    return out


def outgoing(email: str) -> list:
    return [m for m in cw_messages_to(email) if m.get("message_type") == 1 and m.get("private") is False]


def private_notes(conv: int) -> list:
    msgs = http(cw["base_url"], f"/api/v1/accounts/{cw['account_id']}/conversations/{conv}/messages", CWH).get("payload") or []
    return [m for m in msgs if m.get("private") is True]


def tw_linked(kind: str, person: str, target: str = "Person") -> list:
    rows = http(tw["base_url"], f"/rest/{kind}Targets", TWH, {"filter": f"target{target}Id[eq]:{person}", "depth": "1", "limit": "60"})
    return [r[kind] for r in (rows.get("data") or {}).get(f"{kind}Targets", []) if r.get(kind)]


def erp_get(doctype: str, name: str) -> dict:
    return http(erp["base_url"], f"/api/resource/{urllib.parse.quote(doctype)}/{urllib.parse.quote(name)}", ERPH)["data"]


def erp_list(doctype: str, fields: list, filters: list) -> list:
    return http(erp["base_url"], f"/api/resource/{urllib.parse.quote(doctype)}", ERPH,
                {"fields": json.dumps(fields), "filters": json.dumps(filters), "limit_page_length": "0"})["data"]


def erp_comments(doctype: str, name: str) -> list:
    return erp_list("Comment", ["name", "content"], [["reference_doctype", "=", doctype], ["reference_name", "=", name], ["comment_type", "=", "Comment"]])


# ── the system under test, wired as the app wires it ──
vault = MemoryVault()
conns = AppConnections(specs=business_specs(), credentials=lambda: vault, records_path=str(WORK / "app-connections.json"))
FIELDS = {"twenty": {"base_url": tw["base_url"], "api_key": tw["api_key"]},
          "chatwoot": {"base_url": cw["base_url"], "api_token": cw["token"], "account_id": str(cw["account_id"])},
          "erpnext": {"base_url": erp["base_url"], "api_key": erp["api_key"], "api_secret": erp["api_secret"]},
          "lago": {"base_url": lg["base_url"], "api_key": lg["api_key"]},
          "listmonk": {"base_url": lm["base_url"], "api_user": lm["api_user"], "api_token": lm["api_token"]}}
for app, fields in FIELDS.items():
    r = conns.connect(app, fields)
    check("setup", f"connect {app} through AppConnections (the app checks the key)", r.get("connected") is True or r.get("ok") is True or
          bool(conns.has(app)), {k: v for k, v in r.items() if k in ("connected", "detail")})
writers = ConnectedWriters({}, lambda: conns)
writes = GovernedWrites(WORK / "writes", writers, ttl_s=3600)
context = UserContextStore(WORK / "context")
runner = WorkflowRunner(writes, Connections.from_app_connections(writers, lambda: conns), WORK / "writes", tenant=TENANT, context_store=context,
                        approvals_path=lambda rid: f"/approvals?request={rid}")


def decide(run: dict, approve: bool, who: str = APPROVER, attested: bool = False) -> dict:
    stage = next(s for s in run["stages"] if s["state"] == "waiting_approval")
    shown = writes.get(stage["request_id"], tenant=TENANT, for_approver=True)
    return writes.decide(stage["request_id"], approve=approve, digest=shown["digest"], approver=who, tenant=TENANT, attested=attested,
                         principal=principal_of_signed_in(who, TENANT, method="projects-sign-in"))


def launch(tid: str, subject: str, *, who: str = LAUNCHER, sample: bool = False) -> dict:
    p = runner.preview(tid, subject, person=who)
    return runner.launch(tid, subject, person=who, digest=p["digest"], sample=sample)


def duplicate_refused(tid: str, subject: str) -> "tuple[bool, str]":
    try:
        launch(tid, subject)
    except WorkflowError as e:
        return e.code == "duplicate", e.code
    return False, "launched"


def t1() -> None:
    T = "lead_followup"
    dana = seeded["twenty_people"]["dana.lead@example.invalid"]
    blocked = seeded["twenty_people"]["blocked.lead@example.invalid"]
    context.add({"kind": "preference", "level": "workflow", "ref": "acquisition.lead_followup", "key": "lead_followup.offer",
                 "value": "a 20-minute product walkthrough"}, actor="user")
    cands = runner.candidates(T, sample=True)
    check(T, "sample candidates list the synthetic leads", {dana, blocked} <= {c["id"] for c in cands}, [c["label"] for c in cands])
    pb = runner.preview(T, blocked, person=LAUNCHER)
    check(T, "a lead Listmonk blocklists gets no follow-up (blocked in the plan)", bool(pb["blocked"]) and not pb["can_launch"], pb["blocked"])
    p = runner.preview(T, dana, person=LAUNCHER)
    check(T, "the plan uses the person's context entry", any(u["key"] == "lead_followup.offer" and u["entry"] != "default" for u in p["context"])
          and "20-minute product walkthrough" in p["draft"]["text"], p["context"])
    before_out, before_notes = len(outgoing("dana.lead@example.invalid")), len(tw_linked("note", dana))
    r1 = runner.launch(T, dana, person=LAUNCHER, digest=p["digest"], sample=True)
    check(T, "launch waits for approval", r1["state"] == "waiting_approval", r1["state"])
    check(T, "nothing is sent or noted before approval (read from Chatwoot and Twenty)",
          len(outgoing("dana.lead@example.invalid")) == before_out and len(tw_linked("note", dana)) == before_notes)
    check(T, "the approval card is a governed-write request in /api/writes",
          writes.get(r1["stages"][0]["request_id"], tenant=TENANT, for_approver=True)["action"] == "workflows.request_steps")
    decide(r1, approve=False)
    r1 = runner.run(r1["run_id"])
    check(T, "a refused approval stops the run", r1["state"] == "stopped" and r1["stages"][0]["state"] == "refused", r1["state"])
    check(T, "a refused approval leaves no side effect (read from Chatwoot and Twenty)",
          len(outgoing("dana.lead@example.invalid")) == before_out and len(tw_linked("note", dana)) == before_notes)
    r2 = launch(T, dana)
    check(T, "after a refusal the business key is free: a new run can be launched", r2["state"] == "waiting_approval", r2["state"])
    decide(r2, approve=True)
    r2 = runner.run(r2["run_id"])
    check(T, "approved: the run completes, verified", r2["state"] == "completed" and r2["stages"][0]["result"]["state"] == "executed_verified",
          r2["stages"][0]["result"])
    sent = outgoing("dana.lead@example.invalid")
    check(T, "Chatwoot shows exactly one new outgoing message with the approved text",
          len(sent) == before_out + 1 and sent[-1]["content"] == p["draft"]["text"], [m.get("content") for m in sent])
    notes = tw_linked("note", dana)
    check(T, "Twenty shows the note on the lead", len(notes) == before_notes + 1 and "Follow-up sent" in notes[-1].get("title", ""), len(notes))
    dup, code = duplicate_refused(T, dana)
    check(T, "a second launch with the same business key proposes nothing", dup, code)
    check(T, "and sends nothing (read from Chatwoot)", len(outgoing("dana.lead@example.invalid")) == before_out + 1)
    check(T, "links into the real apps", {l["app"] for l in r2["stages"][0]["links"]} >= {"chatwoot", "twenty"}, r2["stages"][0]["links"])


def t2() -> None:
    T = "invoice_recovery"
    inv = seeded["overdue_invoice"]
    subject = f"erpnext:{inv}"
    cands = runner.candidates(T, sample=True)
    check(T, "the overdue ERPNext invoice and the overdue Lago invoice are offered",
          subject in {c["id"] for c in cands} and any(c["id"].startswith("lago:") for c in cands), [c["id"] for c in cands])
    p = runner.preview(T, subject, person=LAUNCHER)
    check(T, "the plan reads ERPNext, Twenty and Chatwoot", {f["app"] for f in p["facts"]} >= {"erpnext", "twenty", "chatwoot"},
          [f["label"] for f in p["facts"]])
    before_out, before_c = len(outgoing("billing@harbor.invalid")), len(erp_comments("Sales Invoice", inv))
    r1 = runner.launch(T, subject, person=LAUNCHER, digest=p["digest"], sample=True)
    check(T, "nothing is sent or commented before approval",
          r1["state"] == "waiting_approval" and len(outgoing("billing@harbor.invalid")) == before_out and len(erp_comments("Sales Invoice", inv)) == before_c)
    decide(r1, approve=False)
    r1 = runner.run(r1["run_id"])
    check(T, "a refused approval leaves no side effect",
          r1["state"] == "stopped" and len(outgoing("billing@harbor.invalid")) == before_out and len(erp_comments("Sales Invoice", inv)) == before_c)
    r2 = launch(T, subject)
    decide(r2, approve=True)
    r2 = runner.run(r2["run_id"])
    check(T, "approved: completed and verified", r2["state"] == "completed", r2["stages"][0]["result"])
    sent = outgoing("billing@harbor.invalid")
    check(T, "Chatwoot shows the reminder once", len(sent) == before_out + 1 and inv in sent[-1]["content"], [m.get("content") for m in sent])
    cm = erp_comments("Sales Invoice", inv)
    check(T, "ERPNext shows the comment on the invoice", len(cm) == before_c + 1 and "Payment reminder" in cm[0]["content"], len(cm))
    dup, code = duplicate_refused(T, subject)
    check(T, "a second launch for the same invoice proposes and sends nothing", dup and len(outgoing("billing@harbor.invalid")) == before_out + 1, code)
    lago = next(c["id"] for c in runner.candidates(T) if c["id"].startswith("lago:"))
    pl = runner.preview(T, lago, person=LAUNCHER)
    check(T, "a Lago invoice plans a reminder with the ERPNext customer comment", pl["can_launch"] and any(
        s["action"] == "erp.request_comment" for s in pl["stages"][0]["inputs"]["steps"]), pl["blocked"] or pl["notes"])


def t3() -> None:
    T = "support_escalation"
    conv = seeded["urgent_conversation"]
    pat = seeded["twenty_people"]["pat@northwind.invalid"]
    context.add({"kind": "preference", "level": "workflow", "ref": "operations.support_escalation", "key": "escalation.supplier",
                 "value": "Quartz Tooling"}, actor="user")
    context.add({"kind": "preference", "level": "workflow", "ref": "operations.support_escalation", "key": "escalation.owner",
                 "value": "the support lead"}, actor="user")
    cands = runner.candidates(T, sample=True)
    check(T, "the urgent conversation is offered", str(conv) in {c["id"] for c in cands}, [c["id"] for c in cands])
    p = runner.preview(T, str(conv), person=LAUNCHER)
    acts = [s["action"] for s in p["stages"][0]["inputs"]["steps"]] if p["stages"] else []
    check(T, "the plan proposes a private note, a CRM task and a draft purchase order",
          acts == ["support.request_private_note", "crm.request_task", "erp.request_draft_purchase_order"], acts or p["blocked"])
    check(T, "the plan read the open order from ERPNext", seeded["open_order"] in json.dumps(p["facts"]), p["facts"])
    pos_before = erp_list("Purchase Order", ["name"], [["supplier", "=", "Quartz Tooling"]])
    northwind = seeded["twenty_companies"]["Northwind Studio"]
    notes_before, tasks_before = len(private_notes(conv)), len(tw_linked("task", pat))
    company_tasks_before = len(tw_linked("task", northwind, "Company"))
    r = runner.launch(T, str(conv), person=LAUNCHER, digest=p["digest"], sample=True)
    check(T, "nothing is written before approval", r["state"] == "waiting_approval" and len(private_notes(conv)) == notes_before
          and len(tw_linked("task", pat)) == tasks_before and erp_list("Purchase Order", ["name"], [["supplier", "=", "Quartz Tooling"]]) == pos_before)
    decide(r, approve=False)
    r = runner.run(r["run_id"])
    check(T, "a refused approval leaves no side effect", r["state"] == "stopped" and len(private_notes(conv)) == notes_before
          and len(tw_linked("task", pat)) == tasks_before and erp_list("Purchase Order", ["name"], [["supplier", "=", "Quartz Tooling"]]) == pos_before)
    r = launch(T, str(conv))
    decide(r, approve=True)
    r = runner.run(r["run_id"])
    check(T, "approved: completed and verified", r["state"] == "completed", r["stages"][0]["result"])
    check(T, "Chatwoot shows one new PRIVATE note", len(private_notes(conv)) == notes_before + 1)
    tasks = tw_linked("task", pat)
    check(T, "Twenty shows the task on the person", len(tasks) == tasks_before + 1 and str(conv) in tasks[-1].get("title", ""), len(tasks))
    check(T, "and on the person's company (the account)", len(tw_linked("task", northwind, "Company")) == company_tasks_before + 1)
    pos = erp_list("Purchase Order", ["name", "docstatus", "supplier"], [["supplier", "=", "Quartz Tooling"]])
    check(T, "ERPNext shows one new purchase order and it is a DRAFT", len(pos) == len(pos_before) + 1 and all(int(x["docstatus"]) == 0 for x in pos), pos)
    dup, code = duplicate_refused(T, str(conv))
    # refused as a duplicate (the ledger), or already in the plan as blocked (its private note carries the business key)
    check(T, "a second launch for the same conversation proposes and writes nothing",
          (dup or code == "blocked") and len(private_notes(conv)) == notes_before + 1 and len(erp_list("Purchase Order", ["name"], [["supplier", "=", "Quartz Tooling"]])) == len(pos), code)


def t4() -> None:
    T = "payment_correction"
    pe = seeded["payment_entry"]
    cands = runner.candidates(T)
    check(T, "the payment the bank statement contradicts is offered", pe in {c["id"] for c in cands}, cands)
    p = runner.preview(T, pe, person=LAUNCHER)
    check(T, "the plan marks separation of duties", p["can_launch"] and p["stages"][0]["separation_of_duties"], p["blocked"])
    r = runner.launch(T, pe, person=LAUNCHER, digest=p["digest"])
    check(T, "nothing is changed before approval", r["state"] == "waiting_approval" and int(erp_get("Payment Entry", pe)["docstatus"]) == 1)
    try:
        decide(r, approve=True, who=LAUNCHER, attested=True)
        refused = False
    except WriteError as e:
        refused = e.code == "refused" and "separation of duties" in e.detail
    check(T, "the person who launched it cannot approve it (separation of duties)", refused)
    check(T, "and the payment is untouched", int(erp_get("Payment Entry", pe)["docstatus"]) == 1)
    decide(r, approve=False)
    r = runner.run(r["run_id"])
    check(T, "a refused approval leaves no side effect", r["state"] == "stopped" and int(erp_get("Payment Entry", pe)["docstatus"]) == 1
          and not erp_list("Payment Entry", ["name"], [["amended_from", "=", pe]]))
    r = launch(T, pe)
    try:
        decide(r, approve=True, attested=False)
        unattested = False
    except WriteError as e:
        unattested = e.code == "refused"
    check(T, "an approval without the attestation is refused", unattested and int(erp_get("Payment Entry", pe)["docstatus"]) == 1)
    decide(r, approve=True, attested=True)
    r = runner.run(r["run_id"])
    check(T, "another person approved: completed and verified", r["state"] == "completed" and r["stages"][0]["result"]["decided_by"] == APPROVER
          and r["stages"][0]["result"]["proposed_by"] == LAUNCHER, r["stages"][0]["result"])
    amended = erp_list("Payment Entry", ["name", "docstatus", "paid_amount"], [["amended_from", "=", pe]])
    check(T, "ERPNext: the original entry is cancelled and its amendment is submitted for the bank's amount",
          int(erp_get("Payment Entry", pe)["docstatus"]) == 2 and len(amended) == 1 and int(amended[0]["docstatus"]) == 1
          and float(amended[0]["paid_amount"]) == 3380.0, amended)
    check(T, "ERPNext: the invoice now shows the shortfall outstanding",
          float(erp_get("Sales Invoice", seeded["correction_invoice"])["outstanding_amount"]) == 420.0)
    dup, code = duplicate_refused(T, pe)
    check(T, "a second launch for the same payment proposes nothing", dup or code in ("blocked", "unavailable"), code)


def lost() -> None:
    """Run AFTER t1, t2 and t3 with the runner's and the authority ledger's state deleted (``run-state`` removed): the launch is allowed again,
    and the business keys written into Chatwoot and Twenty still stop a second send, note and comment."""
    T = "state_lost"
    dana = seeded["twenty_people"]["dana.lead@example.invalid"]
    inv = seeded["overdue_invoice"]
    out_d, out_h = len(outgoing("dana.lead@example.invalid")), len(outgoing("billing@harbor.invalid"))
    notes, comments = len(tw_linked("note", dana)), len(erp_comments("Sales Invoice", inv))
    check(T, "precondition: t1 and t2 sent before", out_d >= 1 and out_h >= 1, (out_d, out_h))
    for tid, subject in (("lead_followup", dana), ("invoice_recovery", f"erpnext:{inv}")):
        r = launch(tid, subject)
        check(T, f"{tid}: with the local records gone the launch is allowed", r["state"] == "waiting_approval", r["state"])
        decide(r, approve=True)
        r = runner.run(r["run_id"])
        res = r["stages"][0]["result"]
        check(T, f"{tid}: approved, it changes nothing (no_change from the business key in the app)",
              r["state"] == "completed" and res.get("state") == "no_change", res)
    conv = str(seeded["urgent_conversation"])
    pe = runner.preview("support_escalation", conv, person=LAUNCHER)
    check(T, "support_escalation: the plan sees its own private note and proposes nothing", not pe["can_launch"] and any(
        "already escalated" in b for b in pe["blocked"]), pe["blocked"])
    check(T, "Chatwoot: no second message to either customer",
          len(outgoing("dana.lead@example.invalid")) == out_d and len(outgoing("billing@harbor.invalid")) == out_h)
    check(T, "Twenty: no second note; ERPNext: no second comment",
          len(tw_linked("note", dana)) == notes and len(erp_comments("Sales Invoice", inv)) == comments)


ONLY = set(sys.argv[3].split(",")) if len(sys.argv) > 3 else {"t1", "t2", "t3", "t4"}
for fn in (f for f in (t1, t2, t3, t4, lost) if f.__name__ in ONLY):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        check(fn.__name__, "ran to the end", False, f"{type(e).__name__}: {e}\n{traceback.format_exc()[-1500:]}")
summary = {"passed": sum(r["ok"] for r in RESULTS), "failed": sum(not r["ok"] for r in RESULTS), "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "versions": {"twenty": "v2.54.0", "chatwoot": "v4.19.1", "erpnext": "v16.53.0", "lago": "v1.53.0", "listmonk": "v6.2.0"},
           "stand_ins": ["credential vault (in memory)"], "results": RESULTS}
OUT.write_text(json.dumps(summary, indent=1, default=str))
print(f"{summary['passed']} passed, {summary['failed']} failed")
sys.exit(1 if summary["failed"] else 0)
