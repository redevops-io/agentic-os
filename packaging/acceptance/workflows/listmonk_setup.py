"""Create an API user in a FRESH throwaway Listmonk (v6) through its own admin sign-in, and write its token (0600).

    WF_LM_URL=http://127.0.0.1:<port> WF_LM_ADMIN=<superadmin password> python listmonk_setup.py <output file>

The superadmin is created by the container at first start (LISTMONK_ADMIN_USER / LISTMONK_ADMIN_PASSWORD). Nothing is printed but facts.
"""
import http.cookiejar
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

B = os.environ["WF_LM_URL"].rstrip("/")
jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def req(method, path, data=None, form=None):
    body, headers = None, {"Accept": "application/json"}
    if form is not None:
        body, headers["Content-Type"] = urllib.parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
    elif data is not None:
        body, headers["Content-Type"] = json.dumps(data).encode(), "application/json"
    with op.open(urllib.request.Request(B + path, data=body, headers=headers, method=method), timeout=60) as r:
        return r.status, r.read().decode()


_, page = req("GET", "/admin/login")
nonce = (re.search(r'name="nonce"\s+value="([^"]+)"', page) or re.search(r'value="([^"]+)"\s+name="nonce"', page))
form = {"username": "wfadmin", "password": os.environ["WF_LM_ADMIN"], "next": "/admin"}
if nonce:
    form["nonce"] = nonce.group(1)
try:
    req("POST", "/admin/login", form=form)
except urllib.error.HTTPError as e:
    if e.code not in (302, 303):
        sys.exit(f"the Listmonk sign-in failed: HTTP {e.code}")
_, roles = req("GET", "/api/roles/users")
role = next((r["id"] for r in json.loads(roles)["data"] if r.get("name", "").lower() in ("super admin", "superadmin", "admin")), None)
role = role or json.loads(roles)["data"][0]["id"]
_, made = req("POST", "/api/users", {"username": "wfapi", "type": "api", "status": "enabled", "user_role_id": role, "name": "Workflow QA"})
user = json.loads(made)["data"]
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"base_url": B, "api_user": user["username"], "api_token": user["password"]}, f)
print(json.dumps({"api_user_created": True}))
