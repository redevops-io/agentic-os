"""The HTTP half of ./suite.sh: create the keys the cores allow over their API, seed one synthetic tenant into every core, read it
back with each key, and write the connection manifest.

    python -I suite_bootstrap.py provision|seed|verify

Runs in a throwaway container of the Projects image on the suite's compose network (suite.sh `run_bootstrap`), so the cores are
reached by service name and nothing needs Python on the host. Standard library only (plus PyYAML, which the image has).

Files: /state/keys.env (0600, the compose --env-file; read and updated here), /state/seed.json (the seeded records' ids, no secret),
/state/connection-manifest.json (0600, the manifest, schema aos.suite-manifest/v1: addresses and key references, never a value). Nothing secret is printed: every line this
prints is a core name, a step and a count or an id.

Every step is idempotent: a key that already works is kept, a record that already exists (found by its name or e-mail) is reused.
"""
from __future__ import annotations

import base64
import datetime as dt
import http.cookiejar
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("SUITE_STATE", "/state"))
KEYS = STATE / "keys.env"
SEED = STATE / "seed.json"
MANIFEST = STATE / "connection-manifest.json"
HERE = Path(__file__).resolve().parent
DATASET = json.loads((HERE / "tenant.json").read_text(encoding="utf-8"))
SUITES = json.loads((HERE / "suites.json").read_text(encoding="utf-8"))   # the x-suites table of compose.yml (tests keep them equal)
ADMIN_EMAIL = "suite-admin@example.com"


# ---- keys.env ----------------------------------------------------------------------------------------------------------
def read_keys() -> dict:
    out = {}
    for line in KEYS.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


K = read_keys()


def key(name: str) -> str:
    return K.get(name, "")


def store(name: str, value: str) -> None:
    """Replace NAME=... in keys.env (or append it), keeping the file 0600; the value is never printed."""
    lines = KEYS.read_text(encoding="utf-8").splitlines()
    done, out = False, []
    for line in lines:
        if line.startswith(name + "="):
            if not done:
                out.append(f"{name}={value}")
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f"{name}={value}")
    tmp = KEYS.with_name(KEYS.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, KEYS)
    K[name] = value


def write_private(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def say(msg: str) -> None:
    print(f"  {msg}", flush=True)


# ---- HTTP --------------------------------------------------------------------------------------------------------------
class HttpError(Exception):
    def __init__(self, code: int, body: str):
        super().__init__(f"HTTP {code}: {body[:300]}")
        self.code, self.body = code, body


class Client:
    def __init__(self, base: str, headers: dict | None = None, cookies: bool = False):
        self.base = base.rstrip("/")
        self.headers = dict(headers or {})
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())) if cookies \
            else urllib.request.build_opener()

    def call(self, method: str, path: str, *, json_body=None, form=None, params=None, headers=None, timeout=120, raw=False):
        url = self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        h = {"Accept": "application/json", **self.headers, **(headers or {})}
        data = None
        if json_body is not None:
            data, h["Content-Type"] = json.dumps(json_body).encode(), "application/json"
        elif form is not None:
            data, h["Content-Type"] = urllib.parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise HttpError(e.code, e.read().decode("utf-8", "replace")[:500]) from None
        if raw:
            return body
        return json.loads(body) if body.strip() else {}

    def get(self, path, **kw):
        return self.call("GET", path, **kw)

    def post(self, path, **kw):
        return self.call("POST", path, **kw)


def retry(fn, what: str, attempts: int = 20, delay: float = 6.0):
    last = None
    for _ in range(attempts):
        try:
            return fn()
        except (HttpError, OSError) as e:      # a core that is up but still warming (502/503, connection reset)
            last = e
            time.sleep(delay)
    raise SystemExit(f"suite: {what} did not succeed ({type(last).__name__}: {getattr(last, 'code', '')})")


def active_cores() -> list[str]:
    only = os.environ.get("SUITE_CORES", "").split()
    if only:
        return only
    cores: list[str] = []
    for p in os.environ.get("SUITE_PROFILES", "workflows").split():
        for c in SUITES.get(p, []):
            if c not in cores:
                cores.append(c)
    return cores


def active_suites() -> list[str]:
    out = []
    for p in os.environ.get("SUITE_PROFILES", "workflows").split():
        for s in ([*SUITES["_workflow_suites"]] if p == "workflows" else [p]):
            if s not in out:
                out.append(s)
    return out


def tenant_name() -> str:
    return key("TENANT") or DATASET["tenant"]["name"]


def today() -> dt.date:
    return dt.date.today()


# ---- the cores ---------------------------------------------------------------------------------------------------------
ERP = "http://erpnext-frontend:8080"


def erp_admin() -> Client:
    c = Client(ERP, {"Host": "frontend"}, cookies=True)
    retry(lambda: c.post("/api/method/login", form={"usr": "Administrator", "pwd": key("ERPNEXT_ADMIN_PASSWORD")}), "ERPNext sign-in")
    return c


def erp_api() -> Client:
    return Client(ERP, {"Host": "frontend", "Authorization": f"token {key('ERPNEXT_API_KEY')}:{key('ERPNEXT_API_SECRET')}"})


def erp_company_abbr(name: str) -> str:
    return "".join(w[0] for w in re.findall(r"[A-Za-z0-9]+", name))[:5].upper() or "SUITE"


def provision_erpnext() -> None:
    admin = erp_admin()
    done = admin.get("/api/method/frappe.client.get_value", params={"doctype": "System Settings", "fieldname": "setup_complete"})
    if not (done.get("message") or {}).get("setup_complete") in (1, "1", True):
        year = today().year
        args = {"language": "English", "country": DATASET["tenant"]["country"], "timezone": DATASET["tenant"]["timezone"],
                "currency": key("SUITE_CURRENCY") or "USD", "company_name": tenant_name(), "company_abbr": erp_company_abbr(tenant_name()),
                "chart_of_accounts": "Standard", "fy_start_date": f"{year}-01-01", "fy_end_date": f"{year}-12-31", "domains": [],
                "setup_demo": 0, "full_name": "Suite Administrator", "email": ADMIN_EMAIL, "password": key("ERPNEXT_ADMIN_PASSWORD")}
        retry(lambda: admin.post("/api/method/frappe.desk.page.setup_wizard.setup_wizard.setup_complete", form={"args": json.dumps(args)},
                                 timeout=600), "ERPNext setup wizard", attempts=3, delay=20)
        say("erpnext: setup wizard completed (company, chart of accounts, fiscal year)")
    if key("ERPNEXT_API_KEY") and key("ERPNEXT_API_SECRET"):
        try:
            erp_api().get("/api/method/frappe.auth.get_logged_user")
            say("erpnext: API key works (kept)")
            return
        except HttpError:
            pass
    admin = erp_admin()                               # the setup wizard ends the session it ran in
    try:
        msg = admin.post("/api/method/frappe.core.doctype.user.user.generate_keys", form={"user": "Administrator"}).get("message") or {}
    except HttpError as e:
        raise SystemExit(f"suite: ERPNext refused to create the API key ({e.code}): {e.body[:300]}") from None
    api_key = msg.get("api_key") or (admin.get("/api/resource/User/Administrator").get("data") or {}).get("api_key")
    if not (api_key and msg.get("api_secret")):
        raise SystemExit("suite: ERPNext did not return an API key pair")
    store("ERPNEXT_API_KEY", api_key)
    store("ERPNEXT_API_SECRET", msg["api_secret"])
    say("erpnext: API key pair created")


LM = "http://listmonk:9000"


def lm_api() -> Client:
    return Client(LM, {"Authorization": f"token {key('LISTMONK_API_USER')}:{key('LISTMONK_API_TOKEN')}"})


def provision_listmonk() -> None:
    if key("LISTMONK_API_USER") and key("LISTMONK_API_TOKEN"):
        try:
            lm_api().get("/api/lists", params={"per_page": 1})
            say("listmonk: API user works (kept)")
            return
        except HttpError:
            pass
    admin = Client(LM, cookies=True)
    retry(lambda: admin.get("/admin/login", raw=True), "Listmonk")
    page = admin.get("/admin/login", raw=True)
    nonce = re.search(r'name="nonce"\s+value="([^"]+)"', page)
    form = {"username": "admin", "password": key("LISTMONK_ADMIN_PASSWORD")}
    if nonce:
        form["nonce"] = nonce.group(1)
    admin.call("POST", "/admin/login", form=form, raw=True)
    name = "rails-suite"
    users = (admin.get("/api/users").get("data") or [])
    for u in users if isinstance(users, list) else []:
        if u.get("username") == name:
            admin.call("DELETE", f"/api/users/{u['id']}")          # its token cannot be read back: make a new one
    roles = admin.get("/api/roles/users").get("data") or []
    role = next((r["id"] for r in roles if str(r.get("name", "")).lower() in ("super admin", "admin")), roles[0]["id"] if roles else 1)
    made = admin.post("/api/users", json_body={"username": name, "name": name, "type": "api", "status": "enabled", "user_role_id": role,
                                               "email": "", "password_login": False}).get("data") or {}
    token = made.get("password") or made.get("api_key") or ""
    if not token:
        raise SystemExit("suite: Listmonk did not return the API user's token")
    store("LISTMONK_API_USER", name)
    store("LISTMONK_API_TOKEN", token)
    say("listmonk: API user created")


TW = "http://twenty:3000"


def tw_gql(query: str, variables: dict | None = None, token: str | None = None, path: str = "/metadata") -> dict:
    # no Origin header: Twenty issues its session cookie to a request without one (a server-side client), and refuses an
    # origin that is not its own front end
    h: dict[str, str] = {}
    if token:
        h["Authorization"] = "Bearer " + token
    out = Client(TW, h).post(path, json_body={"query": query, "variables": variables or {}})
    if out.get("errors"):
        raise HttpError(400, json.dumps(out["errors"])[:400])
    return out.get("data") or {}


def tw_api() -> Client:
    return Client(TW, {"Authorization": "Bearer " + key("TWENTY_API_KEY")})


def provision_twenty() -> None:
    if key("TWENTY_API_KEY"):
        try:
            tw_api().get("/rest/companies", params={"limit": 1})
            say("twenty: API key works (kept)")
            return
        except HttpError:
            pass
    if not key("TWENTY_ADMIN_PASSWORD"):
        store("TWENTY_ADMIN_PASSWORD", "Aa1!" + secrets.token_hex(12))
    origin = key("TWENTY_SERVER_URL") or "http://localhost:3010"
    email, pw = ADMIN_EMAIL, key("TWENTY_ADMIN_PASSWORD")
    # the administrator: sign in, or sign up the first time (an earlier run may have stopped after the sign-up)
    fields = "{availableWorkspaces{availableWorkspacesForSignIn{id}} tokens{accessOrWorkspaceAgnosticToken{token}}}"
    try:
        d = tw_gql("mutation($e:String!,$p:String!){signIn(email:$e,password:$p)" + fields + "}", {"e": email, "p": pw})["signIn"]
    except HttpError:
        d = tw_gql("mutation($e:String!,$p:String!){signUp(email:$e,password:$p)" + fields + "}", {"e": email, "p": pw})["signUp"]
    agnostic = d["tokens"]["accessOrWorkspaceAgnosticToken"]["token"]
    if (d.get("availableWorkspaces") or {}).get("availableWorkspacesForSignIn"):
        d = tw_gql("mutation($e:String!,$p:String!,$o:String!){getLoginTokenFromCredentials(email:$e,password:$p,origin:$o){loginToken{token}}}",
                   {"e": email, "p": pw, "o": origin})
        login = d["getLoginTokenFromCredentials"]["loginToken"]["token"]
    else:     # single-workspace mode: the administrator's sign-up creates the one workspace
        d = tw_gql("mutation($i:SignUpInNewWorkspaceInput){signUpInNewWorkspace(input:$i){loginToken{token} workspace{id}}}",
                   {"i": {"displayName": tenant_name()}}, token=agnostic)
        login = d["signUpInNewWorkspace"]["loginToken"]["token"]
    d = tw_gql("mutation($t:String!,$o:String!){getAuthTokensFromLoginToken(loginToken:$t,origin:$o){tokens{accessOrWorkspaceAgnosticToken{token}}}}",
               {"t": login, "o": origin})
    access = d["getAuthTokensFromLoginToken"]["tokens"]["accessOrWorkspaceAgnosticToken"]["token"]
    try:      # a new workspace is activated with its display name (a no-op error once it is active)
        tw_gql("mutation($d:ActivateWorkspaceInput!){activateWorkspace(data:$d){id}}", {"d": {"displayName": tenant_name()}}, token=access)
        say("twenty: workspace created and activated")
    except HttpError:
        pass
    expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3650)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    roles = tw_gql("query{getRoles{id label}}", token=access).get("getRoles") or []
    role = next((r["id"] for r in roles if r["label"] == "Admin"), None)
    made = tw_gql("mutation($i:CreateApiKeyInput!){createApiKey(input:$i){id}}",
                  {"i": {"name": "rails-suite", "expiresAt": expires, **({"roleId": role} if role else {})}}, token=access)
    tok = tw_gql("mutation($id:UUID!,$e:String!){generateApiKeyToken(apiKeyId:$id,expiresAt:$e){token}}",
                 {"id": made["createApiKey"]["id"], "e": expires}, token=access)["generateApiKeyToken"]["token"]
    store("TWENTY_API_KEY", tok)
    say("twenty: administrator and API key created")


MB = "http://metabase:3000"


CD_EXAMPLE_WATCHES = ("https://news.ycombinator.com/", "https://changedetection.io/CHANGELOG.txt")   # what a new datastore adds


def provision_changedetection() -> None:
    """The key is read by suite.sh (from the datastore). Here: remove the two example watches changedetection.io adds to a new
    datastore, so the installation watches only what its apps add (it fetches them once at first start; nothing after this)."""
    api = Client("http://changedetection:5000", {"x-api-key": key("CD_API_KEY")})
    watches = retry(lambda: api.get("/api/v1/watch"), "changedetection.io")
    removed = 0
    for uuid, w in (watches or {}).items():
        if (w or {}).get("url") in CD_EXAMPLE_WATCHES:
            api.call("DELETE", f"/api/v1/watch/{uuid}")
            removed += 1
    say(f"changedetection: {removed} example watch(es) removed" if removed else "changedetection: no example watches")


def provision_metabase() -> None:
    email = key("METABASE_ADMIN_EMAIL") or ADMIN_EMAIL
    c = Client(MB)
    props = retry(lambda: c.get("/api/session/properties"), "Metabase")
    token = props.get("setup-token")
    if token and not props.get("has-user-setup"):
        c.post("/api/setup", json_body={"token": token, "user": {"email": email, "password": key("METABASE_ADMIN_PASSWORD"),
                                                                 "first_name": "Suite", "last_name": "Administrator", "site_name": tenant_name()},
                                        "prefs": {"site_name": tenant_name(), "allow_tracking": False}})
        say("metabase: administrator created")
    c.post("/api/session", json_body={"username": email, "password": key("METABASE_ADMIN_PASSWORD")})
    store("METABASE_ADMIN_EMAIL", email)
    say("metabase: administrator sign-in works")


UM = "http://umami:3000"


def provision_umami() -> None:
    c = Client(UM)
    user = key("UMAMI_ADMIN_USER") or "admin"
    if not key("UMAMI_ADMIN_PASS"):
        store("UMAMI_ADMIN_PASS", secrets.token_hex(16))
    try:
        tok = c.post("/api/auth/login", json_body={"username": user, "password": key("UMAMI_ADMIN_PASS")})["token"]
    except HttpError:      # a fresh Umami has the product's documented first password; replace it at once
        tok = retry(lambda: c.post("/api/auth/login", json_body={"username": "admin", "password": "umami"}), "Umami first sign-in")["token"]
        Client(UM, {"Authorization": "Bearer " + tok}).post("/api/me/password", json_body={"currentPassword": "umami", "newPassword": key("UMAMI_ADMIN_PASS")})
        say("umami: first password replaced")
        # the change ends the session it was made with: sign in again with the new password
        tok = c.post("/api/auth/login", json_body={"username": user, "password": key("UMAMI_ADMIN_PASS")})["token"]
    store("UMAMI_ADMIN_USER", user)
    api = Client(UM, {"Authorization": "Bearer " + tok})
    sites = api.get("/api/websites").get("data") or []
    site = next((s for s in sites if s.get("name") == tenant_name()), None)
    if not site:
        site = api.post("/api/websites", json_body={"name": tenant_name(), "domain": DATASET["tenant"]["domain"]})
    store("UMAMI_WEBSITE_ID", site["id"])
    say("umami: administrator and website ready")


PROVISION = {"erpnext": provision_erpnext, "listmonk": provision_listmonk, "twenty": provision_twenty,
             "metabase": provision_metabase, "umami": provision_umami, "changedetection": provision_changedetection}


# ---- the synthetic tenant ----------------------------------------------------------------------------------------------
def seed_twenty(out: dict) -> None:
    api = tw_api()

    def find(obj: str, flt: str):
        rows = (api.get(f"/rest/{obj}", params={"filter": flt, "limit": 1}).get("data") or {}).get(obj) or []
        return rows[0]["id"] if rows else None

    ids = {"company_ids": {}, "person_ids": {}, "opportunity_ids": {}}
    for acct in DATASET["accounts"]:
        cid = find("companies", f'name[eq]:"{acct["name"]}"')
        if not cid:
            cid = api.post("/rest/companies", json_body={"name": acct["name"], "domainName": {"primaryLinkUrl": "https://" + acct["domain"]}}
                           )["data"]["createCompany"]["id"]
        ids["company_ids"][acct["key"]] = cid
        c = acct["contact"]
        pid = find("people", f'emails.primaryEmail[eq]:"{c["email"]}"')
        if not pid:
            pid = api.post("/rest/people", json_body={"name": {"firstName": c["first"], "lastName": c["last"]}, "emails": {"primaryEmail": c["email"]},
                                                      "jobTitle": c["title"], "companyId": cid})["data"]["createPerson"]["id"]
        ids["person_ids"][acct["key"]] = pid
        opp = acct.get("opportunity")
        if opp:
            oid = find("opportunities", f'name[eq]:"{opp["name"]}"')
            if not oid:
                oid = api.post("/rest/opportunities", json_body={"name": opp["name"], "stage": opp["stage"], "companyId": cid, "pointOfContactId": pid,
                                                                 "amount": {"amountMicros": opp["amount"] * 1_000_000, "currencyCode": key("SUITE_CURRENCY") or "USD"}}
                               )["data"]["createOpportunity"]["id"]
            ids["opportunity_ids"][acct["key"]] = oid
    out["twenty"] = ids
    say(f"twenty: {len(ids['company_ids'])} companies, {len(ids['person_ids'])} people, {len(ids['opportunity_ids'])} opportunities")


def seed_erpnext(out: dict) -> None:
    api = erp_api()
    company = tenant_name()

    def find(doctype: str, filters: list):
        rows = api.get(f"/api/resource/{urllib.parse.quote(doctype)}", params={"filters": json.dumps(filters), "limit_page_length": 1}).get("data") or []
        return rows[0]["name"] if rows else None

    def insert(doc: dict) -> dict:
        return api.post(f"/api/resource/{urllib.parse.quote(doc['doctype'])}", json_body=doc)["data"]

    def submit(doc: dict) -> dict:
        return api.post("/api/method/frappe.client.submit", json_body={"doc": doc})["message"]

    def default(doctype: str, fallback: str) -> str:
        rows = api.get(f"/api/resource/{urllib.parse.quote(doctype)}", params={"limit_page_length": 1}).get("data") or []
        return rows[0]["name"] if rows else fallback

    group = find("Customer Group", [["is_group", "=", 0]]) or default("Customer Group", "All Customer Groups")
    territory = find("Territory", [["is_group", "=", 0]]) or default("Territory", "All Territories")
    # A demo replacement supplier. Selecting it remains a workflow-scoped user decision.
    supplier_name = "Summit Demo Supply"
    supplier = find("Supplier", [["supplier_name", "=", supplier_name]])
    if not supplier:
        supplier_group = find("Supplier Group", [["is_group", "=", 0]]) or default("Supplier Group", "All Supplier Groups")
        supplier = insert({"doctype": "Supplier", "supplier_name": supplier_name, "supplier_group": supplier_group,
                           "supplier_type": "Company"})["name"]
    item_group = find("Item Group", [["is_group", "=", 0]]) or default("Item Group", "All Item Groups")
    for item in DATASET["items"]:
        if not find("Item", [["item_code", "=", item["code"]]]):
            insert({"doctype": "Item", "item_code": item["code"], "item_name": item["name"], "item_group": item_group, "stock_uom": "Nos",
                    "is_stock_item": 0, "standard_rate": item["rate"], "description": item["name"]})
    ids = {"company": company, "site": "frontend", "replacement_supplier": supplier, "customers": {}, "sales_invoice_ids": {}, "sales_order_ids": {}, "payment_entry_ids": {}, "lead_ids": {}}
    t = today()
    # ERPNext refuses a posting date outside an active fiscal year, and the setup wizard makes only the year it ran in. Early in a year the
    # back-dated invoices and payments (days_ago) fall in the previous year, so every calendar year the seed posts into must exist first.
    posted = [t] + [t - dt.timedelta(days=d) for acct in DATASET["accounts"] for inv in acct.get("invoices", [])
                    for d in [inv["days_ago"]] + ([inv["payment"]["days_ago"]] if inv.get("payment") else [])]
    for day in sorted({d.year: d for d in sorted(posted, reverse=True)}.values()):
        if not find("Fiscal Year", [["year_start_date", "<=", day.isoformat()], ["year_end_date", ">=", day.isoformat()], ["disabled", "=", 0]]):
            insert({"doctype": "Fiscal Year", "year": str(day.year), "year_start_date": f"{day.year}-01-01", "year_end_date": f"{day.year}-12-31"})
            say(f"erpnext: fiscal year {day.year} added (the seed posts into it)")
    for acct in DATASET["accounts"]:
        if acct.get("lead_only"):
            c = acct["contact"]
            lid = find("Lead", [["email_id", "=", c["email"]]])
            if not lid:
                lid = insert({"doctype": "Lead", "first_name": c["first"], "last_name": c["last"], "email_id": c["email"], "company_name": acct["name"],
                              "status": "Lead", "source": "Website", "company": company})["name"]
            ids["lead_ids"][acct["key"]] = lid
            continue
        cust = find("Customer", [["customer_name", "=", acct["name"]]])
        if not cust:
            cust = insert({"doctype": "Customer", "customer_name": acct["name"], "customer_type": "Company", "customer_group": group,
                           "territory": territory, "email_id": acct["contact"]["email"]})["name"]
        ids["customers"][acct["key"]] = cust
        for inv in acct.get("invoices", []):
            title = f'{inv["ref"]} {acct["name"]}'
            name = find("Sales Invoice", [["customer", "=", cust], ["remarks", "=", title]])
            if not name:
                posting = t - dt.timedelta(days=inv["days_ago"])
                doc = insert({"doctype": "Sales Invoice", "customer": cust, "company": company, "set_posting_time": 1,
                              "posting_date": posting.isoformat(), "due_date": (posting + dt.timedelta(days=inv["terms_days"])).isoformat(),
                              "remarks": title, "items": [{"item_code": i["code"], "qty": i["qty"], "rate": i["rate"]} for i in inv["lines"]]})
                name = submit(doc)["name"]
            ids["sales_invoice_ids"][inv["ref"]] = name
            pay = inv.get("payment")
            if pay:
                pe = find("Payment Entry", [["party", "=", cust], ["reference_no", "=", pay["reference"]]])
                if not pe:
                    draft = api.post("/api/method/erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry",
                                     json_body={"dt": "Sales Invoice", "dn": name})["message"]
                    draft.update({"reference_no": pay["reference"], "reference_date": (t - dt.timedelta(days=pay["days_ago"])).isoformat(),
                                  "posting_date": (t - dt.timedelta(days=pay["days_ago"])).isoformat(),
                                  "paid_amount": pay["amount"], "received_amount": pay["amount"],
                                  "remarks": pay["remarks"]})
                    for ref in draft.get("references") or []:
                        ref["allocated_amount"] = pay["amount"]
                    draft.pop("name", None)
                    draft["doctype"] = "Payment Entry"
                    pe = submit(insert(draft))["name"]
                ids["payment_entry_ids"][pay["reference"]] = pe
        for so in acct.get("sales_orders", []):
            name = find("Sales Order", [["customer", "=", cust], ["po_no", "=", so["ref"]]])
            if not name:
                doc = insert({"doctype": "Sales Order", "customer": cust, "company": company, "po_no": so["ref"],
                              "transaction_date": t.isoformat(), "delivery_date": (t + dt.timedelta(days=so["deliver_in_days"])).isoformat(),
                              "items": [{"item_code": i["code"], "qty": i["qty"], "rate": i["rate"],
                                         "delivery_date": (t + dt.timedelta(days=so["deliver_in_days"])).isoformat()} for i in so["lines"]]})
                name = submit(doc)["name"]
            ids["sales_order_ids"][so["ref"]] = name
    out["erpnext"] = ids
    say(f"erpnext: {len(ids['customers'])} customers, {len(ids['lead_ids'])} lead, {len(ids['sales_invoice_ids'])} invoices "
        f"({len(ids['payment_entry_ids'])} with a payment), {len(ids['sales_order_ids'])} open sales order")


CW = "http://chatwoot:3000"


def cw_api() -> Client:
    return Client(CW, {"api_access_token": key("CHATWOOT_API_TOKEN")})


def seed_chatwoot(out: dict) -> None:
    api, acct_id, inbox = cw_api(), key("CHATWOOT_ACCOUNT_ID"), key("CHATWOOT_INBOX_ID")
    base = f"/api/v1/accounts/{acct_id}"
    ids = {"account_id": int(acct_id), "inbox_id": int(inbox), "contact_ids": {}, "conversation_ids": {}}
    for acct in DATASET["accounts"]:
        c = acct["contact"]
        found = (api.get(f"{base}/contacts/search", params={"q": c["email"]}).get("payload") or [])
        if found:
            contact = found[0]
        else:
            contact = api.post(f"{base}/contacts", json_body={"name": f'{c["first"]} {c["last"]}', "email": c["email"], "inbox_id": int(inbox),
                                                             "additional_attributes": {"company_name": acct["name"]}})["payload"]["contact"]
        ids["contact_ids"][acct["key"]] = contact["id"]
        for conv in acct.get("conversations", []):
            existing = api.get(f"{base}/contacts/{contact['id']}/conversations").get("payload") or []
            mine = [x for x in existing if (x.get("custom_attributes") or {}).get("suite_ref") == conv["ref"]]
            if mine:
                cid = mine[0]["id"]
            else:
                ci = api.post(f"{base}/contacts/{contact['id']}/contact_inboxes", json_body={"inbox_id": int(inbox)})
                made = api.post(f"{base}/conversations", json_body={"source_id": ci["source_id"], "inbox_id": int(inbox), "contact_id": contact["id"],
                                                                    "custom_attributes": {"suite_ref": conv["ref"]},
                                                                    "message": {"content": conv["message"]}})
                cid = made["id"]
                if conv.get("priority"):
                    api.post(f"{base}/conversations/{cid}/toggle_priority", json_body={"priority": conv["priority"]})
            ids["conversation_ids"][conv["ref"]] = cid
    out["chatwoot"] = ids
    say(f"chatwoot: {len(ids['contact_ids'])} contacts, {len(ids['conversation_ids'])} conversations")


LAGO = "http://lago-api:3000"


def lago_api() -> Client:
    return Client(LAGO, {"Authorization": "Bearer " + key("LAGO_API_KEY")})


def seed_lago(out: dict) -> None:
    api, cur = lago_api(), key("SUITE_CURRENCY") or "USD"
    for item in DATASET["items"]:
        try:
            api.get(f"/api/v1/add_ons/{item['code']}")
        except HttpError as e:
            if e.code != 404:
                raise
            api.post("/api/v1/add_ons", json_body={"add_on": {"name": item["name"], "code": item["code"],
                                                              "amount_cents": int(item["rate"] * 100), "amount_currency": cur}})
    ids = {"customer_external_ids": {}, "invoice_ids": {}}
    for acct in DATASET["accounts"]:
        if acct.get("lead_only"):
            continue
        ext = "suite-" + acct["key"]
        api.post("/api/v1/customers", json_body={"customer": {"external_id": ext, "name": acct["name"], "email": acct["contact"]["email"],
                                                                "currency": cur}})              # an upsert by external_id
        ids["customer_external_ids"][acct["key"]] = ext
        existing = api.get("/api/v1/invoices", params={"external_customer_id": ext, "per_page": 50}).get("invoices") or []
        for inv in acct.get("invoices", []):
            if not inv.get("lago"):
                continue
            # the idempotency key is the invoice's metadata suite_ref (Lago has no external id for a one-off invoice)
            mine = [x for x in existing if any(m.get("key") == "suite_ref" and m.get("value") == inv["ref"] for m in x.get("metadata") or [])]
            if mine:
                ids["invoice_ids"][inv["ref"]] = mine[0]["lago_id"]
                continue
            made = api.post("/api/v1/invoices", json_body={"invoice": {"external_customer_id": ext, "currency": cur, "fees": [
                {"add_on_code": i["code"], "units": i["qty"], "unit_amount_cents": int(i["rate"] * 100)} for i in inv["lines"]]}})["invoice"]
            api.call("PUT", f"/api/v1/invoices/{made['lago_id']}", json_body={"invoice": {"metadata": [{"key": "suite_ref", "value": inv["ref"]}]}})
            ids["invoice_ids"][inv["ref"]] = made["lago_id"]
    # Lago's API issues an invoice today and has no call that backdates one. The overdue-invoice template needs one that is
    # overdue, so suite.sh sets the dates of these invoices inside Lago (rails runner) from this file: ids and dates only.
    overdue = []
    for acct in DATASET["accounts"]:
        for inv in acct.get("invoices", []):
            if inv.get("lago") and inv["ref"] in ids["invoice_ids"] and inv["days_ago"] > inv["terms_days"]:
                issued = today() - dt.timedelta(days=inv["days_ago"])
                overdue.append(f"{ids['invoice_ids'][inv['ref']]} {issued.isoformat()} {(issued + dt.timedelta(days=inv['terms_days'])).isoformat()}")
    fd = os.open(STATE / "lago_overdue.txt", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("".join(line + "\n" for line in overdue))
    ids["overdue_invoice_ids"] = [line.split()[0] for line in overdue]
    out["lago"] = ids
    say(f"lago: {len(ids['customer_external_ids'])} customers, {len(ids['invoice_ids'])} invoices ({len(overdue)} to mark overdue)")


def seed_listmonk(out: dict) -> None:
    api = lm_api()
    lname = f"{tenant_name()} customers"
    lists = api.get("/api/lists", params={"query": lname, "per_page": 50}).get("data", {}).get("results") or []
    lst = next((x for x in lists if x.get("name") == lname), None)
    if not lst:
        lst = api.post("/api/lists", json_body={"name": lname, "type": "private", "optin": "single", "tags": ["rails-suite"]})["data"]
    ids = {"list_id": lst["id"], "subscriber_ids": {}}
    for acct in DATASET["accounts"]:
        c = acct["contact"]
        q = api.get("/api/subscribers", params={"query": f"subscribers.email = '{c['email']}'", "per_page": 1}).get("data", {}).get("results") or []
        if q:
            sid = q[0]["id"]
        else:
            sid = api.post("/api/subscribers", json_body={"email": c["email"], "name": f'{c["first"]} {c["last"]}', "status": "enabled",
                                                          "lists": [lst["id"]], "preconfirm_subscriptions": True,
                                                          "attribs": {"company": acct["name"], "suite_ref": acct["key"]}})["data"]["id"]
        ids["subscriber_ids"][acct["key"]] = sid
    out["listmonk"] = ids
    say(f"listmonk: list {lst['id']} with {len(ids['subscriber_ids'])} subscribers")


SEEDERS = {"twenty": seed_twenty, "erpnext": seed_erpnext, "chatwoot": seed_chatwoot, "lago": seed_lago, "listmonk": seed_listmonk}


# ---- read-back, and the manifest ---------------------------------------------------------------------------------------
def first_account() -> dict:
    return next(a for a in DATASET["accounts"] if a.get("invoices"))


def check_twenty() -> str:
    acct = first_account()
    rows = (tw_api().get("/rest/companies", params={"filter": f'name[eq]:"{acct["name"]}"', "limit": 1}).get("data") or {}).get("companies") or []
    return "ready" if rows else "seed_missing"


def check_erpnext() -> str:
    api = erp_api()
    api.get("/api/method/frappe.auth.get_logged_user")
    rows = api.get("/api/resource/Customer", params={"filters": json.dumps([["customer_name", "=", first_account()["name"]]])}).get("data") or []
    return "ready" if rows else "seed_missing"


def check_chatwoot() -> str:
    found = cw_api().get(f"/api/v1/accounts/{key('CHATWOOT_ACCOUNT_ID')}/contacts/search", params={"q": first_account()["contact"]["email"]}).get("payload") or []
    return "ready" if found else "seed_missing"


def check_lago() -> str:
    c = lago_api().get(f"/api/v1/customers/suite-{first_account()['key']}")
    return "ready" if c.get("customer") else "seed_missing"


def check_listmonk() -> str:
    q = lm_api().get("/api/subscribers", params={"query": f"subscribers.email = '{first_account()['contact']['email']}'", "per_page": 1})
    return "ready" if (q.get("data") or {}).get("results") else "seed_missing"


def check_metabase() -> str:
    Client(MB).post("/api/session", json_body={"username": key("METABASE_ADMIN_EMAIL"), "password": key("METABASE_ADMIN_PASSWORD")})
    return "ready"


def check_umami() -> str:
    tok = Client(UM).post("/api/auth/login", json_body={"username": key("UMAMI_ADMIN_USER"), "password": key("UMAMI_ADMIN_PASS")})["token"]
    Client(UM, {"Authorization": "Bearer " + tok}).get(f"/api/websites/{key('UMAMI_WEBSITE_ID')}")
    return "ready"


def check_changedetection() -> str:
    Client("http://changedetection:5000", {"x-api-key": key("CD_API_KEY")}).get("/api/v1/systeminfo")
    return "ready"


def check_postiz() -> str:
    return "ready" if key("POSTIZ_API_KEY") else "no_key"


CHECKS = {"twenty": check_twenty, "erpnext": check_erpnext, "chatwoot": check_chatwoot, "lago": check_lago, "listmonk": check_listmonk,
          "metabase": check_metabase, "umami": check_umami, "changedetection": check_changedetection, "postiz": check_postiz}

CORES = {   # label, host port setting, default port, internal url, health path, auth, version
    "twenty": ("Twenty CRM", "TWENTY_PORT", 3010, "http://twenty:3000", "/healthz", {"kind": "bearer", "key_ref": "TWENTY_API_KEY"}, "v2.54.0"),
    "erpnext": ("ERPNext", "ERPNEXT_PORT", 8092, ERP, "/api/method/ping",
                {"kind": "frappe_token", "key_ref": "ERPNEXT_API_KEY", "secret_ref": "ERPNEXT_API_SECRET"}, "v16.53.0"),
    "chatwoot": ("Chatwoot", "CHATWOOT_PORT", 3003, CW, "/api", {"kind": "header", "header": "api_access_token", "key_ref": "CHATWOOT_API_TOKEN"}, "v4.19.1"),
    "lago": ("Lago", "LAGO_API_PORT", 3020, LAGO, "/health", {"kind": "bearer", "key_ref": "LAGO_API_KEY"}, "v1.53.0"),
    "listmonk": ("Listmonk", "LISTMONK_PORT", 9000, LM, "/health", {"kind": "token_pair", "user_ref": "LISTMONK_API_USER", "key_ref": "LISTMONK_API_TOKEN"}, "v6.2.0"),
    "metabase": ("Metabase", "METABASE_PORT", 3001, MB, "/api/health",
                 {"kind": "password_login", "user_ref": "METABASE_ADMIN_EMAIL", "key_ref": "METABASE_ADMIN_PASSWORD", "login_path": "/api/session"}, "2026-10-23"),
    "umami": ("Umami", "UMAMI_PORT", 3002, UM, "/api/heartbeat",
              {"kind": "password_login", "user_ref": "UMAMI_ADMIN_USER", "key_ref": "UMAMI_ADMIN_PASS", "login_path": "/api/auth/login"}, "3.4.1"),
    "changedetection": ("changedetection.io", "CHANGEDETECTION_PORT", 5001, "http://changedetection:5000", "/",
                        {"kind": "header", "header": "x-api-key", "key_ref": "CD_API_KEY"}, "0.60.8"),
    "postiz": ("Postiz", "POSTIZ_PORT", 4200, "http://postiz:5000", "/", {"kind": "api_key", "header": "Authorization", "key_ref": "POSTIZ_API_KEY"}, "2026-10-23"),
}
SUITE_PORTS = {"revenue": ("SUITE_REVENUE_PORT", 8301), "intelligence": ("SUITE_INTELLIGENCE_PORT", 8302), "finance": ("SUITE_FINANCE_PORT", 8303),
               "customer-success": ("SUITE_CUSTOMER_SUCCESS_PORT", 8304), "content": ("SUITE_CONTENT_PORT", 8305),
               "security-compliance": ("SUITE_SECURITY_COMPLIANCE_PORT", 8306)}
SUITE_READS = {   # one read-only capability per suite that reads a core, invoked with the control token
    "finance": ("billing", "billing.summary"),            # Lago: KPIs, open and overdue invoices
    "revenue": ("outreach-engine", "outreach.refresh"),   # Twenty: the pipeline
    # customer-success: support's capabilities all have side effects and lifecycle.segment does not read Listmonk, so the
    # suite is checked by its manifest; its cores are checked by their own authenticated reads above
}


#: core -> (provider of agentic_os/app_connections.py, its setup-card fields). A secret field is {"ref": NAME}: the NAME line of keys.env,
#: never the value. A non-secret identifier (Chatwoot account_id, Umami website_id, a user name) is a plain field holding its value,
#: never a ref. Cores with no provider there (metabase, changedetection) have no connection.
CONNECTIONS = {
    "twenty": ("twenty", {"api_key": {"ref": "TWENTY_API_KEY"}}),
    "erpnext": ("erpnext", {"api_key": {"ref": "ERPNEXT_API_KEY"}, "api_secret": {"ref": "ERPNEXT_API_SECRET"}}),
    "chatwoot": ("chatwoot", {"api_token": {"ref": "CHATWOOT_API_TOKEN"}, "account_id": "CHATWOOT_ACCOUNT_ID"}),
    "lago": ("lago", {"api_key": {"ref": "LAGO_API_KEY"}}),
    "listmonk": ("listmonk", {"api_user": "LISTMONK_API_USER", "api_token": {"ref": "LISTMONK_API_TOKEN"}}),
    "umami": ("umami", {"username": "UMAMI_ADMIN_USER", "password": {"ref": "UMAMI_ADMIN_PASS"}, "website_id": "UMAMI_WEBSITE_ID"}),
    "postiz": ("postiz", {"api_key": {"ref": "POSTIZ_API_KEY"}}),
}


def connection(core: str, base_url: str) -> dict | None:
    if core not in CONNECTIONS:
        return None
    provider, spec = CONNECTIONS[core]
    fields: dict = {"base_url": base_url}
    for name, v in spec.items():
        if isinstance(v, dict):
            if not key(v["ref"]):
                return None            # the key does not exist (yet): nothing to connect
            fields[name] = dict(v)
        elif key(v):
            fields[name] = key(v)      # a plain, non-secret value (a user name, an account or website id)
    return {"provider": provider, "fields": fields}


#: the fields of `auth` and `connection.fields` that name a keys.env line instead of holding a value
REF_FIELDS = ("ref", "key_ref", "secret_ref", "user_ref")


def refs_of(obj) -> list[str]:
    """Every keys.env name an auth block or a connection refers to."""
    if isinstance(obj, dict):
        return [n for k, v in obj.items() for n in ([v] if k in REF_FIELDS and isinstance(v, str) else refs_of(v))]
    if isinstance(obj, list):
        return [n for v in obj for n in refs_of(v)]
    return []


def drop_unresolved(svc: dict) -> bool:
    """The manifest never points at an empty key: a service whose auth or connection names a keys.env line that is empty loses
    those references (and its connection), and its status says which names are missing. True when something was missing."""
    missing = sorted({n for n in refs_of([svc.get("auth"), svc.get("connection")]) if not key(n)})
    if not missing:
        return False
    svc.pop("connection", None)
    if isinstance(svc.get("auth"), dict):
        svc["auth"] = {k: v for k, v in svc["auth"].items() if k not in REF_FIELDS}
    svc["missing_keys"] = missing
    note = "keys missing in keys.env: " + ", ".join(missing)
    svc["status"] = note if svc.get("status") in (None, "ready") else f"{svc['status']}; {note}"
    return True


def host_url(setting: str, default: int) -> str:
    bind = key("AOS_BIND_ADDR") or "127.0.0.1"
    return f"http://{'127.0.0.1' if bind in ('0.0.0.0', '') else bind}:{key(setting) or default}"


def verify() -> int:
    seeded = json.loads(SEED.read_text()) if SEED.exists() else {}
    services, bad = [], 0
    for core in active_cores():
        label, port_setting, port, internal, health, auth, version = CORES[core]
        try:
            status = CHECKS[core]()
        except (HttpError, OSError, KeyError, ValueError) as e:
            status = f"unhealthy ({type(e).__name__} {getattr(e, 'code', '')})".strip()
        bad += status != "ready"
        url = host_url(port_setting, port)
        svc = {"id": core, "label": label, "url": url, "kind": "core"}
        conn = connection(core, url)
        if conn:
            svc["connection"] = conn
        svc.update({"internal_url": internal, "health": health, "version": version, "auth": auth, "tenant": seeded.get(core, {}),
                    "status": status})
        services.append(svc)
        say(f"{core}: {status}")
    for s in active_suites():
        setting, port = SUITE_PORTS[s]
        c = Client(f"http://suite-{s}:8300", {"Authorization": "Bearer " + key("AGENTIC_OS_CONTROL_TOKEN")})
        try:
            man = c.get("/suite")
            status = "ready"
            if s in SUITE_READS:
                app, cap = SUITE_READS[s]
                res = c.post(f"/m/{app}/invoke", json_body={"capability": cap, "inputs": {}}).get("result") or {}
                failed = res.get("connected") is False or res.get("ok") is False or res.get("error") or res.get("status") == "error"
                status = f"core not connected ({app}.{cap.split('.', 1)[1]})" if failed else "ready"
        except (HttpError, OSError) as e:
            man, status = {}, f"unhealthy ({type(e).__name__} {getattr(e, 'code', '')})".strip()
        bad += status != "ready"
        services.append({"id": f"suite-{s}", "label": f"{s.replace('-', ' ').title()} suite", "url": host_url(setting, port), "kind": "suite",
                         "internal_url": f"http://suite-{s}:8300", "health": "/health", "manifest": "/suite",
                         "image": f"{key('SUITE_REGISTRY') or 'ghcr.io/redevops-io'}/rails-suite-{s}:{key('SUITE_VERSION')}",
                         "apps": man.get("apps", []), "cores": SUITES.get(s, []),
                         "auth": {"kind": "bearer", "key_ref": "AGENTIC_OS_CONTROL_TOKEN"}, "status": status})
        say(f"suite-{s}: {status}")
    services.append({"id": "projects", "label": "Projects", "url": host_url("PROJECTS_HTTP_PORT", 8090), "kind": "console",
                     "internal_url": "http://projects:8787", "health": "/healthz", "auth": {"kind": "basic", "ref": "OUTREACH_BASIC_AUTH"},
                     "status": "ready"})
    for svc in services:
        was_ready = svc.get("status") == "ready"
        if drop_unresolved(svc):
            bad += was_ready             # a service that was already not ready is counted once
            say(f"{svc['id']}: {svc['status']}")
    assert all(key(n) for svc in services for n in refs_of([svc.get("auth"), svc.get("connection")])), "an unresolved key reference"
    host_state = os.environ.get("SUITE_STATE_HOST", str(STATE))
    write_private(MANIFEST, {
        "schema": "aos.suite-manifest/v1",
        "suite": "community",
        "env_dir": host_state,           # the suite's own state folder (the .rails-suite-state marker): where model.env goes
        "services": services,
        "secrets": {"store": "file", "path": f"{host_state}/keys.env", "format": "dotenv", "mode": "0600"},
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "compose_project": os.environ.get("SUITE_PROJECT", ""), "compose_file": os.environ.get("SUITE_COMPOSE_FILE", ""),
        "profiles": os.environ.get("SUITE_PROFILES", "workflows").split(),
        "tenant": {"name": tenant_name(), "slug": DATASET["tenant"]["slug"], "synthetic": True, "currency": key("SUITE_CURRENCY") or "USD"}})
    cores = sum(1 for x in services if x["kind"] == "core")
    say(f"manifest written ({cores} cores, {len(services) - cores - 1} suites); {'all ready' if not bad else str(bad) + ' not ready'}")
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    step = argv[1] if len(argv) > 1 else ""
    cores = active_cores()
    if step == "provision":
        for core in cores:
            if core in PROVISION:
                PROVISION[core]()
        return 0
    if step == "seed":
        out = json.loads(SEED.read_text()) if SEED.exists() else {}
        for core in cores:
            if core in SEEDERS:
                SEEDERS[core](out)
                write_private(SEED, out)
        return 0
    if step == "verify":
        return verify()
    print("usage: suite_bootstrap.py provision|seed|verify", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
