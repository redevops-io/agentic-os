"""REAL-SERVICE run of the four workflow templates against throwaway Twenty, Chatwoot, ERPNext, Lago and Listmonk (synthetic data), driven
through the Projects HTTP routes exactly as a person's browser or the installed app drives them.

    PYTHONPATH=<repo> python real_workflows.py <state dir> <evidence.json> [t1,t2,t3,t4,lost]

The state dir is what run.sh made: the cores' credentials (0600 files) and seeded.json. Two Projects apps are built in this process, each on
its real routes and route layer:

* the INSTALLED APP (templates 1 to 3, and the run with every local record lost): its local capability gate and a session opened with a
  launch code, the person ``local-owner``; the five apps are connected through the app's own connection route (each credential checked with
  the app); approvals are decided on ``/api/writes`` with the session and its CSRF header.
* a HOSTED deployment (template 4): ERPNext configured by the operator; credentials the server validates (the operator's HTTP Basic sign-in,
  the admin token, the tenant's approver token); ``AGENTIC_OS_PEOPLE`` says robin holds the operator sign-in AND the admin token, and sam
  holds the tenant's approver token.

The only stand-in is the credential vault of the installed app (an in-memory one: this is not the desktop's Keychain). Every effect is judged
by reading the core's own API afterwards, never by what the routes say. The installation's approval secret is kept in the state dir, so the
run with every local record lost is the same installation.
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
SECRET_FILE = ST / "approval-secret"                     # the installation's secret: survives the loss of the local records
if not SECRET_FILE.exists():
    SECRET_FILE.write_text(secrets.token_hex(32))
    SECRET_FILE.chmod(0o600)
COMMON = {"AGENTIC_OS_PROFILE": "production", "AGENTIC_OS_APPROVAL_SECRET": SECRET_FILE.read_text().strip(),
          "AGENTIC_OS_PAYMENT_CORRECTIONS": "1", "AGENTIC_OS_BANK_STATEMENTS_DIR": str(ST / "statements")}
os.environ.update(COMMON)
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


# ── the system under test: Projects, through its HTTP routes ──
from fastapi.testclient import TestClient  # noqa: E402

DESKTOP_ENV = {"AGENTIC_OS_APPS": "1", "AGENTIC_OS_WRITES_DIR": str(WORK / "desktop" / "writes"),
               "AGENTIC_OS_AUTHORITY_DB": str(WORK / "desktop" / "authority.db"), "AGENTIC_OS_REPLAY_DB": str(WORK / "desktop" / "replay.db"),
               "AGENTIC_OS_USER_CONTEXT_DIR": str(WORK / "desktop" / "context"), "AGENTIC_OS_LOCAL_AGENTS_DIR": str(WORK / "desktop" / "agents"),
               "AGENTIC_OS_SOURCES_AUDIT_PATH": str(WORK / "desktop" / "audit.jsonl")}
HOSTED_KEYS = {"basic": secrets.token_hex(16), "admin": secrets.token_hex(24), "approver": secrets.token_hex(24)}
HOSTED_ENV = {"AGENTIC_OS_WRITES_DIR": str(WORK / "hosted" / "writes"), "AGENTIC_OS_AUTHORITY_DB": str(WORK / "hosted" / "authority.db"),
              "AGENTIC_OS_REPLAY_DB": str(WORK / "hosted" / "replay.db"), "AGENT_GATEWAY_AGENTS_FILE": str(WORK / "hosted" / "agents.json"),
              "PROJECTS_TENANT": TENANT, "PROJECTS_UI_DIR": str(WORK / "hosted" / "ui"),
              "AGENTIC_OS_TENANT_LIMITS": json.dumps({TENANT: {"policy_refs": ["app:erpnext", "writes:decide", "egress:financial"]}}),
              "OPERATOR_BASIC_AUTH": "operator:" + HOSTED_KEYS["basic"], "AGENTIC_OS_CONTROL_TOKEN": HOSTED_KEYS["admin"],
              "AGENTIC_OS_APPROVER_TOKENS": f"{TENANT}={HOSTED_KEYS['approver']}",
              "AGENTIC_OS_PEOPLE": json.dumps({"robin": ["operator", "admin"], "sam": [f"approver:{TENANT}"]}),
              "ERPNEXT_URL": erp["base_url"], "ERPNEXT_API_KEY": erp["api_key"], "ERPNEXT_API_SECRET": erp["api_secret"]}
OPERATOR = {"Authorization": "Basic " + base64.b64encode(f"operator:{HOSTED_KEYS['basic']}".encode()).decode()}
ADMIN = {"Authorization": "Bearer " + HOSTED_KEYS["admin"]}
SAM = {"Authorization": "Bearer " + HOSTED_KEYS["approver"]}
FIELDS = {"twenty": {"base_url": tw["base_url"], "api_key": tw["api_key"]},
          "chatwoot": {"base_url": cw["base_url"], "api_token": cw["token"], "account_id": str(cw["account_id"])},
          "erpnext": {"base_url": erp["base_url"], "api_key": erp["api_key"], "api_secret": erp["api_secret"]},
          "lago": {"base_url": lg["base_url"], "api_key": lg["api_key"]},
          "listmonk": {"base_url": lm["base_url"], "api_user": lm["api_user"], "api_token": lm["api_token"]}}


class Refused(Exception):
    def __init__(self, status: int, body: dict) -> None:
        super().__init__(f"{status}: {body}")
        self.status, self.body = status, body
        detail = body.get("detail") if isinstance(body, dict) else None
        self.code = (detail or {}).get("error", "") if isinstance(detail, dict) else ""
        self.detail = (detail or {}).get("detail", "") if isinstance(detail, dict) else str(detail or "")


class Http:
    """One caller of a Projects app: the installed app's session (with its CSRF header on writes), or a hosted credential."""

    def __init__(self, client: TestClient, headers: dict, csrf: str = "") -> None:
        self.c, self.h, self.csrf = client, headers, csrf

    def _do(self, method: str, path: str, body=None, ok=(200,)):
        h = dict(self.h)
        if method != "GET" and self.csrf:
            h["X-Agentic-CSRF"] = self.csrf
        r = self.c.request(method, path, headers=h, **({"json": body} if body is not None else {}))
        try:
            data = r.json()
        except ValueError:
            data = {"raw": r.text[:300]}
        if r.status_code not in ok:
            raise Refused(r.status_code, data)
        return data

    def get(self, path: str):
        return self._do("GET", path)

    def post(self, path: str, body=None):
        return self._do("POST", path, body if body is not None else {})


def desktop_app() -> Http:
    """The installed app: its gate, a session from a launch code, and the five apps connected through its own route."""
    for k in HOSTED_ENV:                                     # first: importing projects_api builds its module-level app from the environment
        os.environ.pop(k, None)
    os.environ.update({**COMMON, **DESKTOP_ENV})
    (WORK / "desktop").mkdir(parents=True, exist_ok=True)      # before the import: the module-level app opens its stores there
    from agentic_os import app_connections as ac
    from agentic_os.local_capability import LocalCapability
    from agentic_os.projects_api import LiveProjectionProvider, create_app
    vault = MemoryVault()
    real = ac.build_desktop_connections
    ac.build_desktop_connections = lambda **kw: real(records_path=str(WORK / "desktop" / "app-connections.json"), credentials=lambda: vault)
    cap = LocalCapability(port=8787)
    app = create_app(LiveProjectionProvider(), capability=cap)
    client = TestClient(app, base_url="http://127.0.0.1:8787", raise_server_exceptions=False)
    opened = client.post("/api/local/session", json={"code": cap.issue_launch_code()}).json()
    person = Http(client, {"X-Agentic-Session": opened["session_token"]}, opened["csrf_token"])
    for name, fields in FIELDS.items():
        r = person.post(f"/api/apps/{name}/connect", {"fields": fields})
        check("setup", f"installed app: connect {name} through its connection route (the app checks the key)",
              r.get("connected") is True or r.get("ok") is True, {k: v for k, v in r.items() if k in ("connected", "detail", "reason")})
    return person


def hosted_app() -> TestClient:
    for k in DESKTOP_ENV:
        os.environ.pop(k, None)
    os.environ.update({**COMMON, **HOSTED_ENV})
    (WORK / "hosted" / "ui").mkdir(parents=True, exist_ok=True)
    from agentic_os.projects_api import SampleProjectionProvider, create_app
    (WORK / "hosted" / "ui" / "index.html").write_text("<html></html>")
    return TestClient(create_app(SampleProjectionProvider()), base_url="http://127.0.0.1:8788", raise_server_exceptions=False)


ME: "Http | None" = None


def me() -> Http:
    global ME
    if ME is None:
        ME = desktop_app()
    return ME


def preview(tid: str, subject: str, who: "Http | None" = None) -> dict:
    return (who or me()).post(f"/api/workflows/templates/{tid}/preview", {"subject_id": subject})


def candidates(tid: str, sample: bool = False, who: "Http | None" = None) -> list:
    return (who or me()).get(f"/api/workflows/templates/{tid}/candidates?sample={'true' if sample else 'false'}")["candidates"]


def launch(tid: str, subject: str, *, sample: bool = False, who: "Http | None" = None, p: "dict | None" = None) -> dict:
    p = p or preview(tid, subject, who)
    return (who or me()).post("/api/workflows/runs", {"template_id": tid, "subject_id": subject, "digest": p["digest"], "sample": sample})


def follow(run: dict, who: "Http | None" = None) -> dict:
    return (who or me()).post(f"/api/workflows/runs/{run['run_id']}/refresh")


def card(run: dict, who: "Http | None" = None) -> dict:
    stage = next(s for s in run["stages"] if s["state"] == "waiting_approval")
    return (who or me()).get(f"/api/writes/{stage['request_id']}")


def decide(run: dict, approve: bool, who: "Http | None" = None, attested: bool = False) -> dict:
    shown = card(run, who)
    return (who or me()).post(f"/api/writes/{shown['request_id']}/decision",
                              {"approved": approve, "digest": shown["digest"], **({"attested": True} if attested else {})})


def duplicate_refused(tid: str, subject: str) -> "tuple[bool, str]":
    try:
        launch(tid, subject)
    except Refused as e:
        return e.code == "duplicate", e.code
    return False, "launched"


def add_context(entry: dict) -> None:
    me().post("/api/context/entries", entry)


def t1() -> None:
    T = "lead_followup"
    dana = seeded["twenty_people"]["dana.lead@example.invalid"]
    blocked = seeded["twenty_people"]["blocked.lead@example.invalid"]
    add_context({"kind": "preference", "level": "workflow", "ref": "acquisition.lead_followup", "key": "lead_followup.offer",
                 "value": "a 20-minute product walkthrough"})
    cands = candidates(T, sample=True)
    check(T, "sample candidates list the synthetic leads, addresses masked", {dana, blocked} <= {c["id"] for c in cands}
          and "@" not in json.dumps(cands), [c["label"] for c in cands])
    pb = preview(T, blocked)
    check(T, "a lead Listmonk blocklists gets no follow-up (blocked in the plan)", bool(pb["blocked"]) and not pb["can_launch"], pb["blocked"])
    p = preview(T, dana)
    check(T, "the plan uses the person's context entry", any(u["key"] == "lead_followup.offer" and u["entry"] != "default" for u in p["context"])
          and "20-minute product walkthrough" in p["draft"]["text"], p["context"])
    before_out, before_notes = len(outgoing("dana.lead@example.invalid")), len(tw_linked("note", dana))
    r1 = launch(T, dana, sample=True, p=p)
    check(T, "launch waits for approval", r1["state"] == "waiting_approval", r1["state"])
    check(T, "nothing is sent or noted before approval (read from Chatwoot and Twenty)",
          len(outgoing("dana.lead@example.invalid")) == before_out and len(tw_linked("note", dana)) == before_notes)
    shown = card(r1)
    lines = json.dumps((shown.get("evidence") or {}).get("show"), ensure_ascii=False)
    check(T, "the approval card (/api/writes) shows the address and the exact message",
          shown["action"] == "workflows.request_steps" and "dana.lead@example.invalid" in lines and p["draft"]["text"] in lines, lines)
    decide(r1, approve=False)
    r1 = me().get(f"/api/workflows/runs/{r1['run_id']}")
    check(T, "a refused approval stops the run (followed right after the decision)", r1["state"] == "stopped" and r1["stages"][0]["state"] == "refused",
          r1["state"])
    check(T, "a refused approval leaves no side effect (read from Chatwoot and Twenty)",
          len(outgoing("dana.lead@example.invalid")) == before_out and len(tw_linked("note", dana)) == before_notes)
    r2 = launch(T, dana)
    check(T, "after a refusal the business key is free: a new run can be launched", r2["state"] == "waiting_approval", r2["state"])
    decide(r2, approve=True)
    r2 = follow(r2)
    check(T, "approved: the run completes, verified", r2["state"] == "completed" and r2["stages"][0]["result"]["state"] == "executed_verified",
          r2["stages"][0]["result"])
    sent = outgoing("dana.lead@example.invalid")
    check(T, "Chatwoot shows exactly one new outgoing message with the approved text",
          len(sent) == before_out + 1 and sent[-1]["content"] == p["draft"]["text"], [m.get("content") for m in sent])
    conv = sent[-1]["_conversation"]
    keyed = [m for m in private_notes(conv) if "[wf-" in str(m.get("content"))]
    check(T, "Chatwoot: the business key's reservation note is in the conversation BEFORE the message",
          bool(keyed) and min(int(m["id"]) for m in keyed) < int(sent[-1]["id"]), [m.get("id") for m in keyed])
    notes = tw_linked("note", dana)
    check(T, "Twenty shows the note on the lead", len(notes) == before_notes + 1 and "Follow-up sent" in notes[-1].get("title", ""), len(notes))
    check(T, "what a person launched is attributed to them in the application",
          "Launched by local-owner through a workflow" in str(keyed[0].get("content")), keyed[0].get("content"))
    dup, code = duplicate_refused(T, dana)
    check(T, "a second launch with the same business key proposes nothing", dup, code)
    check(T, "and sends nothing (read from Chatwoot)", len(outgoing("dana.lead@example.invalid")) == before_out + 1)
    check(T, "links into the real apps", {l["app"] for l in r2["stages"][0]["links"]} >= {"chatwoot", "twenty"}, r2["stages"][0]["links"])


def t2() -> None:
    T = "invoice_recovery"
    inv = seeded["overdue_invoice"]
    subject = f"erpnext:{inv}"
    cands = candidates(T, sample=True)
    check(T, "the overdue ERPNext invoice and the overdue Lago invoice are offered",
          subject in {c["id"] for c in cands} and any(c["id"].startswith("lago:") for c in cands), [c["id"] for c in cands])
    p = preview(T, subject)
    check(T, "the plan reads ERPNext, Twenty and Chatwoot", {f["app"] for f in p["facts"]} >= {"erpnext", "twenty", "chatwoot"},
          [f["label"] for f in p["facts"]])
    before_out, before_c = len(outgoing("billing@harbor.invalid")), len(erp_comments("Sales Invoice", inv))
    r1 = launch(T, subject, sample=True, p=p)
    check(T, "nothing is sent or commented before approval",
          r1["state"] == "waiting_approval" and len(outgoing("billing@harbor.invalid")) == before_out and len(erp_comments("Sales Invoice", inv)) == before_c)
    decide(r1, approve=False)
    r1 = follow(r1)
    check(T, "a refused approval leaves no side effect",
          r1["state"] == "stopped" and len(outgoing("billing@harbor.invalid")) == before_out and len(erp_comments("Sales Invoice", inv)) == before_c)
    r2 = launch(T, subject)
    decide(r2, approve=True)
    r2 = follow(r2)
    check(T, "approved: completed and verified", r2["state"] == "completed", r2["stages"][0]["result"])
    sent = outgoing("billing@harbor.invalid")
    check(T, "Chatwoot shows the reminder once", len(sent) == before_out + 1 and inv in sent[-1]["content"], [m.get("content") for m in sent])
    cm = erp_comments("Sales Invoice", inv)
    check(T, "ERPNext shows the comment on the invoice", len(cm) == before_c + 1 and "Payment reminder" in cm[0]["content"], len(cm))
    dup, code = duplicate_refused(T, subject)
    check(T, "a second launch for the same invoice proposes and sends nothing", dup and len(outgoing("billing@harbor.invalid")) == before_out + 1, code)
    lago = next(c["id"] for c in candidates(T) if c["id"].startswith("lago:"))
    pl = preview(T, lago)
    check(T, "a Lago invoice plans a reminder with the ERPNext customer comment", pl["can_launch"] and any(
        s["action"] == "erp.request_comment" for s in pl["stages"][0]["inputs"]["steps"]), pl["blocked"] or pl["notes"])


def t3() -> None:
    T = "support_escalation"
    conv = seeded["urgent_conversation"]
    pat = seeded["twenty_people"]["pat@northwind.invalid"]
    add_context({"kind": "preference", "level": "workflow", "ref": "operations.support_escalation", "key": "escalation.supplier",
                 "value": "Quartz Tooling"})
    add_context({"kind": "preference", "level": "workflow", "ref": "operations.support_escalation", "key": "escalation.owner",
                 "value": "the support lead"})
    cands = candidates(T, sample=True)
    check(T, "the urgent conversation is offered", str(conv) in {c["id"] for c in cands}, [c["id"] for c in cands])
    p = preview(T, str(conv))
    acts = [s["action"] for s in p["stages"][0]["inputs"]["steps"]] if p["stages"] else []
    check(T, "the plan proposes a private note, a CRM task and a draft purchase order",
          acts == ["support.request_private_note", "crm.request_task", "erp.request_draft_purchase_order"], acts or p["blocked"])
    check(T, "the plan read the open order from ERPNext", seeded["open_order"] in json.dumps(p["facts"]), p["facts"])
    pos_before = erp_list("Purchase Order", ["name"], [["supplier", "=", "Quartz Tooling"]])
    northwind = seeded["twenty_companies"]["Northwind Studio"]
    notes_before, tasks_before = len(private_notes(conv)), len(tw_linked("task", pat))
    company_tasks_before = len(tw_linked("task", northwind, "Company"))
    r = launch(T, str(conv), sample=True, p=p)
    check(T, "nothing is written before approval", r["state"] == "waiting_approval" and len(private_notes(conv)) == notes_before
          and len(tw_linked("task", pat)) == tasks_before and erp_list("Purchase Order", ["name"], [["supplier", "=", "Quartz Tooling"]]) == pos_before)
    lines = json.dumps((card(r).get("evidence") or {}).get("show"), ensure_ascii=False)
    check(T, "the approval card lists every line of the draft order", "×" in lines and "Quartz Tooling" in lines, lines)
    decide(r, approve=False)
    r = follow(r)
    check(T, "a refused approval leaves no side effect", r["state"] == "stopped" and len(private_notes(conv)) == notes_before
          and len(tw_linked("task", pat)) == tasks_before and erp_list("Purchase Order", ["name"], [["supplier", "=", "Quartz Tooling"]]) == pos_before)
    r = launch(T, str(conv))
    decide(r, approve=True)
    r = follow(r)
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
    """HOSTED: robin (operator sign-in and admin token) launches; robin's admin token is refused; sam (the tenant's approver) approves."""
    T = "payment_correction"
    pe = seeded["payment_entry"]
    # the installed app: one person, so the correction is offered for team deployments only (owner decision 2026-12-18)
    row = next(t for t in me().get("/api/workflows/templates")["templates"] if t["id"] == T)
    check(T, "installed app: listed as 'Needs a second approver - available on team deployments', not ready",
          row.get("availability") == "team_only" and not row["ready"] and "team deployments" in row.get("unavailable_title", ""), row.get("availability"))
    refused = []
    for label, call in (("records (sample data)", lambda: candidates(T, sample=True)), ("records", lambda: candidates(T)),
                        ("preview", lambda: preview(T, pe)),
                        ("launch with sample data", lambda: me().post("/api/workflows/runs", {"template_id": T, "subject_id": pe,
                                                                                               "digest": "0" * 64, "sample": True}))):
        try:
            call()
            refused.append((label, "allowed"))
        except Refused as e:
            refused.append((label, e.status if e.code == "refused" and "team deployments" in e.detail else f"{e.status} {e.code}"))
    check(T, "installed app: its records, preview and launch are refused (403, team deployments)", all(x == 403 for _, x in refused), refused)
    client = hosted_app()
    robin, robin_admin, sam = Http(client, OPERATOR), Http(client, ADMIN), Http(client, SAM)
    row = next(t for t in robin.get("/api/workflows/templates")["templates"] if t["id"] == T)
    check(T, "hosted (team deployment): listed as available", row.get("availability") == "available" and row["ready"], row.get("missing"))
    cands = candidates(T, who=robin)
    check(T, "hosted: the payment the bank statement contradicts is offered", pe in {c["id"] for c in cands}, cands)
    os.environ["AGENTIC_OS_PEOPLE"] = json.dumps({"robin": ["operator", "admin"]})        # the approver named by nobody
    p0 = preview(T, pe, robin)
    check(T, "with no other known person the correction cannot be launched", not p0["can_launch"] and "second person" in " ".join(p0["blocked"]),
          p0["blocked"])
    os.environ["AGENTIC_OS_PEOPLE"] = HOSTED_ENV["AGENTIC_OS_PEOPLE"]
    p = preview(T, pe, robin)
    check(T, "the plan marks separation of duties and can be launched", p["can_launch"] and p["stages"][0]["separation_of_duties"], p["blocked"])
    try:
        Http(client, {"Authorization": "Bearer " + "x" * 40}).post("/api/workflows/runs", {"template_id": T, "subject_id": pe, "digest": p["digest"]})
        stranger = False
    except Refused as e:
        stranger = e.status in (401, 403)
    check(T, "a credential the server does not know launches nothing", stranger)
    r = launch(T, pe, who=robin, p=p)
    check(T, "nothing is changed before approval", r["state"] == "waiting_approval" and int(erp_get("Payment Entry", pe)["docstatus"]) == 1)
    for label, who in (("operator sign-in", robin), ("admin token", robin_admin)):
        try:
            decide(r, approve=True, who=who, attested=True)
            refused = False
        except Refused as e:
            refused = e.status == 403 and "separation of duties" in e.detail
        check(T, f"the person who launched it cannot approve it with their {label} (separation of duties)", refused)
    check(T, "and the payment is untouched", int(erp_get("Payment Entry", pe)["docstatus"]) == 1)
    decide(r, approve=False, who=sam)
    r = follow(r, robin)
    check(T, "a refused approval leaves no side effect", r["state"] == "stopped" and int(erp_get("Payment Entry", pe)["docstatus"]) == 1
          and not erp_list("Payment Entry", ["name"], [["amended_from", "=", pe]]))
    r = launch(T, pe, who=robin)
    try:
        decide(r, approve=True, who=sam, attested=False)
        unattested = False
    except Refused as e:
        unattested = e.status == 403
    check(T, "an approval without the attestation is refused", unattested and int(erp_get("Payment Entry", pe)["docstatus"]) == 1)
    decide(r, approve=True, who=sam, attested=True)
    r = follow(r, robin)
    check(T, "another person approved: completed and verified", r["state"] == "completed"
          and r["stages"][0]["result"]["decided_by"] == f"approver:{TENANT}" and r["stages"][0]["result"]["proposed_by"] == "operator",
          r["stages"][0]["result"])
    amended = erp_list("Payment Entry", ["name", "docstatus", "paid_amount"], [["amended_from", "=", pe]])
    check(T, "ERPNext: the original entry is cancelled and its amendment is submitted for the bank's amount",
          int(erp_get("Payment Entry", pe)["docstatus"]) == 2 and len(amended) == 1 and int(amended[0]["docstatus"]) == 1
          and float(amended[0]["paid_amount"]) == 3380.0, amended)
    check(T, "ERPNext: the invoice now shows the shortfall outstanding",
          float(erp_get("Sales Invoice", seeded["correction_invoice"])["outstanding_amount"]) == 420.0)
    try:
        launch(T, pe, who=robin)
        again = "launched"
    except Refused as e:
        again = e.code
    check(T, "a second launch for the same payment proposes nothing", again in ("duplicate", "blocked", "unavailable"), again)


def lost() -> None:
    """Run AFTER t1, t2 and t3 with the installed app's local records deleted (``run-state`` removed: runs, ledger, governed writes, app
    connections), the same installation (its approval secret kept): the launch is allowed again, and the business keys written into
    Chatwoot and Twenty still stop a second send, note and comment."""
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
        r = follow(r)
        res = r["stages"][0]["result"]
        check(T, f"{tid}: approved, it changes nothing (no_change from the business key in the app)",
              r["state"] == "completed" and res.get("state") == "no_change", res)
    conv = str(seeded["urgent_conversation"])
    pe = preview("support_escalation", conv)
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
           "stand_ins": ["the installed app's credential vault (in memory)"],
           "through": "the Projects HTTP routes: the installed app (local gate, session, connection routes) for t1-t3 and lost; a hosted app "
                      "(operator sign-in, admin token, tenant approver token, AGENTIC_OS_PEOPLE) for t4", "results": RESULTS}
OUT.write_text(json.dumps(summary, indent=1, default=str))
print(f"{summary['passed']} passed, {summary['failed']} failed")
sys.exit(1 if summary["failed"] else 0)
