"""Complete the first-run wizard of a FRESH throwaway ERPNext and write an API key pair for it (0600). Synthetic company only.

    WF_ERP_URL=http://127.0.0.1:<port> WF_ERP_ADMIN=<admin password> python erpnext_setup.py <output file>

Nothing here targets any other host. The administrator password comes from the environment file run.sh generated; the wizard's own user
password is generated here and never written anywhere.
"""
import http.cookiejar
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ["WF_ERP_URL"].rstrip("/")
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def call(path, data=None):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(BASE + path, data=body, headers={"Accept": "application/json"})
    with opener.open(req, timeout=600) as r:
        return json.loads(r.read().decode() or "{}")


for _ in range(100):                                   # the site answers once the backend has started
    try:
        call("/api/method/ping")
        break
    except Exception:  # noqa: BLE001
        time.sleep(3)
call("/api/method/login", {"usr": "Administrator", "pwd": os.environ["WF_ERP_ADMIN"]})
args = {"language": "English", "country": "United States", "timezone": "America/New_York", "currency": "USD",
        "company_name": "Workflow Synthetic Co", "company_abbr": "WSC", "chart_of_accounts": "Standard",
        "fy_start_date": "2026-01-01", "fy_end_date": "2026-12-31", "domains": [], "setup_demo": 0,
        "full_name": "Synthetic Admin", "email": "admin@example.invalid", "password": "Aa1-" + secrets.token_hex(10)}
done = call("/api/method/frappe.client.get_value", {"doctype": "System Settings", "fieldname": "setup_complete"}).get("message") or {}
if not int(done.get("setup_complete") or 0):
    try:
        call("/api/method/frappe.desk.page.setup_wizard.setup_wizard.setup_complete", {"args": json.dumps(args)})
    except urllib.error.HTTPError as e:
        sys.exit(f"the setup wizard failed: HTTP {e.code}")
call("/api/method/login", {"usr": "Administrator", "pwd": os.environ["WF_ERP_ADMIN"]})   # the wizard ends the session
keys = call("/api/method/frappe.core.doctype.user.user.generate_keys", {"user": "Administrator"}).get("message") or {}
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"base_url": BASE, "api_key": keys.get("api_key"), "api_secret": keys.get("api_secret"), "company": args["company_name"],
               "abbr": args["company_abbr"]}, f)
print(json.dumps({"wizard_completed": True, "keys_written": bool(keys.get("api_key"))}))
