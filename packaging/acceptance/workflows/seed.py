"""Seed the throwaway cores with one synthetic business across Twenty, Chatwoot, ERPNext, Lago and Listmonk, for the workflow templates.

    python seed.py <state dir>        (reads twenty.json, chatwoot.json, erpnext.json, lago.json, listmonk.json there; writes seeded.json)

Every name and address is synthetic (addresses under the reserved .invalid domain). Stdlib only. It prints facts, never a credential.
It also writes the bank's own statement export the payment correction needs (<state dir>/statements/<tenant>/statement.csv).
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ST = sys.argv[1]
TENANT = sys.argv[2] if len(sys.argv) > 2 else "acme"


def load(name):
    with open(os.path.join(ST, name)) as f:
        return json.load(f)


def call(base, method, path, body=None, headers=None, params=None):
    url = base + path + ("?" + urllib.parse.urlencode(params) if params else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", "Accept": "application/json",
                                                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        sys.exit(f"{method} {path} -> HTTP {e.code}: {e.read()[:300].decode(errors='replace')}")


out = {"tenant": TENANT}

# ── ERPNext ──
erp = load("erpnext.json")
EH = {"Authorization": f"token {erp['api_key']}:{erp['api_secret']}"}
CO, AB = erp["company"], erp["abbr"]


def e_insert(doc):
    return call(erp["base_url"], "POST", "/api/resource/" + urllib.parse.quote(doc["doctype"]), doc, EH)["data"]


def e_submit(doc):
    return call(erp["base_url"], "POST", "/api/method/frappe.client.submit", {"doc": doc}, EH)["message"]


for code in ("WIDGET", "GASKET"):
    e_insert({"doctype": "Item", "item_code": code, "item_name": code.title(), "item_group": "Products", "stock_uom": "Nos", "is_stock_item": 0,
              "is_purchase_item": 1, "is_sales_item": 1})
e_insert({"doctype": "Supplier", "supplier_name": "Quartz Tooling", "supplier_group": "Local", "supplier_type": "Company"})
CUSTOMERS = {"Harbor Supplies": "billing@harbor.invalid", "Northwind Studio": "pat@northwind.invalid", "Cedar Foods": "ap@cedar.invalid"}
for name, email in CUSTOMERS.items():
    e_insert({"doctype": "Customer", "customer_name": name, "customer_group": "Commercial", "territory": "United States", "customer_type": "Company"})
    e_insert({"doctype": "Contact", "first_name": name.split()[0], "last_name": "Accounts", "email_ids": [{"email_id": email, "is_primary": 1}],
              "links": [{"link_doctype": "Customer", "link_name": name}]})
inv = e_submit(e_insert({"doctype": "Sales Invoice", "customer": "Harbor Supplies", "company": CO, "posting_date": "2026-10-01", "set_posting_time": 1,
                         "due_date": "2026-11-01", "items": [{"item_code": "WIDGET", "qty": 25, "rate": 50.0}], "remarks": "synthetic: overdue"}))
out["overdue_invoice"] = inv["name"]
so = e_submit(e_insert({"doctype": "Sales Order", "customer": "Northwind Studio", "company": CO, "transaction_date": "2026-12-01",
                        "delivery_date": "2026-12-28", "items": [{"item_code": "GASKET", "qty": 40, "rate": 12.0, "delivery_date": "2026-12-28"}]}))
out["open_order"] = so["name"]
# the month-end difference: the books say 3,800 arrived under WIRE-WF1; the bank's own statement says 3,380
cinv = e_submit(e_insert({"doctype": "Sales Invoice", "customer": "Cedar Foods", "company": CO, "posting_date": "2026-11-20", "set_posting_time": 1,
                          "due_date": "2026-12-20", "items": [{"item_code": "WIDGET", "qty": 76, "rate": 50.0}]}))
e_insert({"doctype": "Bank", "bank_name": "Synthetic Bank"})
e_insert({"doctype": "Account", "account_name": "Operating Bank", "parent_account": f"Bank Accounts - {AB}", "company": CO, "account_type": "Bank",
          "account_currency": "USD"})
e_insert({"doctype": "Bank Account", "account_name": "Operating", "bank": "Synthetic Bank", "account": f"Operating Bank - {AB}", "company": CO,
          "is_company_account": 1})
pe = e_submit(e_insert({"doctype": "Payment Entry", "payment_type": "Receive", "company": CO, "posting_date": "2026-11-28", "party_type": "Customer",
                        "party": "Cedar Foods", "paid_from": f"Debtors - {AB}", "paid_to": f"Operating Bank - {AB}", "paid_amount": 3800.0,
                        "received_amount": 3800.0, "reference_no": "WIRE-WF1", "reference_date": "2026-11-28",
                        "references": [{"reference_doctype": "Sales Invoice", "reference_name": cinv["name"], "allocated_amount": 3800.0}]}))
e_submit(e_insert({"doctype": "Bank Transaction", "date": "2026-11-28", "bank_account": "Operating - Synthetic Bank", "company": CO, "deposit": 3380.0,
                   "currency": "USD", "description": "WIRE-WF1", "reference_number": "WIRE-WF1"}))
out.update(correction_invoice=cinv["name"], payment_entry=pe["name"])
folder = os.path.join(ST, "statements", TENANT)
os.makedirs(folder, exist_ok=True)
with open(os.path.join(folder, "statement.csv"), "w") as f:
    f.write("date,amount,reference,description\n2026-11-25,100,OTHER-0,incoming\n2026-11-28,3380,WIRE-WF1,incoming wire\n2026-12-10,50,OTHER-1,incoming\n")

# ── Twenty ──
tw = load("twenty.json")
TH = {"Authorization": "Bearer " + tw["api_key"]}
comp = call(tw["base_url"], "POST", "/rest/companies", {"name": "Brightside Example", "domainName": {"primaryLinkUrl": "brightside.invalid"}}, TH)
cid = comp["data"]["createCompany"]["id"]
nw = call(tw["base_url"], "POST", "/rest/companies", {"name": "Northwind Studio", "domainName": {"primaryLinkUrl": "northwind.invalid"}}, TH)
nwid = nw["data"]["createCompany"]["id"]
out["twenty_companies"] = {"Brightside Example": cid, "Northwind Studio": nwid}
people = {}
for first, last, email, company in (("Dana", "Lead", "dana.lead@example.invalid", cid), ("Blocked", "Lead", "blocked.lead@example.invalid", None),
                                    ("Pat", "Northwind", "pat@northwind.invalid", nwid), ("Harbor", "Billing", "billing@harbor.invalid", None)):
    body = {"name": {"firstName": first, "lastName": last}, "emails": {"primaryEmail": email}}
    if company:
        body["companyId"] = company
    people[email] = call(tw["base_url"], "POST", "/rest/people", body, TH)["data"]["createPerson"]["id"]
out["twenty_people"] = people

# ── Chatwoot ──
cw = load("chatwoot.json")
CH = {"api_access_token": cw["token"]}
A, I = cw["account_id"], cw["inbox_id"]


def cw_call(method, path, body=None):
    return call(cw["base_url"], method, f"/api/v1/accounts/{A}{path}", body, CH)


def conversation(name, email, text, urgent=False):
    made = cw_call("POST", "/contacts", {"name": name, "email": email, "inbox_id": I})["payload"]
    source = (made.get("contact_inbox") or {}).get("source_id")
    conv = cw_call("POST", "/conversations", {"source_id": source, "inbox_id": I, "contact_id": made["contact"]["id"], "status": "open"})["id"]
    cw_call("POST", f"/conversations/{conv}/messages", {"content": text, "message_type": "incoming", "private": False})
    if urgent:
        cw_call("POST", f"/conversations/{conv}/toggle_priority", {"priority": "urgent"})
    return conv


out["urgent_conversation"] = conversation("Pat Northwind", "pat@northwind.invalid",
                                          "Half of the gaskets in our order arrived damaged. We need replacements before the 28th.", urgent=True)
out["harbor_conversation"] = conversation("Harbor Billing", "billing@harbor.invalid", "Could you send us a copy of the October invoice?")

# ── Lago: the same customer in billing, with an overdue invoice ──
lg = load("lago.json")
LH = {"Authorization": "Bearer " + lg["api_key"]}
call(lg["base_url"], "POST", "/api/v1/customers", {"customer": {"external_id": "harbor-supplies", "name": "Harbor Supplies",
                                                                "email": "billing@harbor.invalid", "currency": "USD"}}, LH)
call(lg["base_url"], "POST", "/api/v1/add_ons", {"add_on": {"name": "Setup", "code": "setup", "amount_cents": 40000, "amount_currency": "USD"}}, LH)
li = call(lg["base_url"], "POST", "/api/v1/invoices", {"invoice": {"external_customer_id": "harbor-supplies", "currency": "USD",
                                                                   "fees": [{"add_on_code": "setup", "units": 1}]}}, LH)
out["lago_invoice"] = li["invoice"]["lago_id"]

# ── Listmonk: Dana is subscribed; the blocked lead is blocklisted ──
lm = load("listmonk.json")
LMH = {"Authorization": "Basic " + base64.b64encode(f"{lm['api_user']}:{lm['api_token']}".encode()).decode()}
lst = call(lm["base_url"], "POST", "/api/lists", {"name": "Leads", "type": "private", "optin": "single"}, LMH)["data"]["id"]
call(lm["base_url"], "POST", "/api/subscribers", {"email": "dana.lead@example.invalid", "name": "Dana Lead", "status": "enabled", "lists": [lst],
                                                  "preconfirm_subscriptions": True}, LMH)
call(lm["base_url"], "POST", "/api/subscribers", {"email": "blocked.lead@example.invalid", "name": "Blocked Lead", "status": "blocklisted",
                                                  "lists": [lst]}, LMH)

fd = os.open(os.path.join(ST, "seeded.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(out, f, indent=1)
print(json.dumps({k: v for k, v in out.items() if k != "twenty_people"}))
