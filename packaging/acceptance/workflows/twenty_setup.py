"""Create a throwaway workspace and an API key in a FRESH self-hosted Twenty, through Twenty's own sign-up and API. Real-service tier set-up.

    TWENTY_BASE=http://127.0.0.1:18701 python twenty_setup.py <output file, mode 0600>

A fresh Twenty has no user and no workspace. This signs up a synthetic user (example.invalid address, password generated here), creates and activates a workspace,
creates an API key with the Admin role and writes the state the harness needs (``base_url``, ``port``, ``image``, ``version``, ``api_key``, ``email``, ``password``, ...) to the output
file. Nothing is printed except non-secret facts. Environment: TWENTY_BASE, TWENTY_PORT, TWENTY_IMAGE (the pinned image reference), TWENTY_SERVICES (comma list).
The flow was found against Twenty v2.54.0 (GraphQL on /metadata); a different version may need a different one.
"""
import datetime
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

B = os.environ["TWENTY_BASE"].rstrip("/")
EMAIL = "qual.owner@example.invalid"


def gql(query, variables=None, token=None, path="/metadata"):
    h = {"Content-Type": "application/json", "Origin": B}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(B + path, data=json.dumps({"query": query, "variables": variables or {}}).encode(), headers=h)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            out = json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"Twenty answered HTTP {e.code} to a {path} request")
    if out.get("errors") and not out.get("data"):
        sys.exit("Twenty refused a request: " + "; ".join(str(e.get("message"))[:120] for e in out["errors"]))
    return out.get("data") or {}


def need(v, step):
    if not v:
        sys.exit(f"could not {step} in the throwaway Twenty")
    return v


def main(out_path: str) -> None:
    pw = "Aa1!" + secrets.token_hex(10)
    d = gql("mutation($e:String!,$p:String!){signUp(email:$e,password:$p){tokens{accessOrWorkspaceAgnosticToken{token}}}}", {"e": EMAIL, "p": pw})
    agnostic = need(d["signUp"]["tokens"]["accessOrWorkspaceAgnosticToken"]["token"], "sign up the synthetic user")
    d = gql("mutation($i:SignUpInNewWorkspaceInput){signUpInNewWorkspace(input:$i){loginToken{token} workspace{id}}}", {"i": {"displayName": "AOS real-service qualification"}}, token=agnostic)
    ws = need(d["signUpInNewWorkspace"], "create the workspace")
    d = gql("mutation($t:String!,$o:String!){getAuthTokensFromLoginToken(loginToken:$t,origin:$o){tokens{accessOrWorkspaceAgnosticToken{token}}}}", {"t": ws["loginToken"]["token"], "o": B})
    access = need(d["getAuthTokensFromLoginToken"]["tokens"]["accessOrWorkspaceAgnosticToken"]["token"], "exchange the login token")
    gql("mutation($d:ActivateWorkspaceInput!){activateWorkspace(data:$d){id activationStatus}}", {"d": {"displayName": "AOS real-service qualification"}}, token=access)
    role = None
    for _ in range(60):                                   # the worker creates the workspace's roles after activation
        roles = gql("query{getRoles{id label}}", token=access).get("getRoles") or []
        role = next((r["id"] for r in roles if r["label"] == "Admin"), None)
        if role:
            break
        time.sleep(2)
    need(role, "find the Admin role (is the worker running?)")
    expires = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    d = gql("mutation($i:CreateApiKeyInput!){createApiKey(input:$i){id}}", {"i": {"name": "aosreal-qualification", "expiresAt": expires, "roleId": role}}, token=access)
    key_id = need(d["createApiKey"]["id"], "create an API key")
    d = gql("mutation($id:UUID!,$e:String!){generateApiKeyToken(apiKeyId:$id,expiresAt:$e){token}}", {"id": key_id, "e": expires}, token=access)
    token = need(d["generateApiKeyToken"]["token"], "generate the API key token")
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        version = json.load(urllib.request.urlopen(B + "/client-config", timeout=30)).get("appVersion", "")
        json.dump({"base_url": B, "port": int(os.environ["TWENTY_PORT"]), "image": os.environ.get("TWENTY_IMAGE", ""), "version": version,
                   "services": [x for x in os.environ.get("TWENTY_SERVICES", "").split(",") if x], "api_key": token, "email": EMAIL, "password": pw,
                   "workspace_id": ws["workspace"]["id"], "api_key_id": key_id}, f)
    print(json.dumps({"workspace_created": True, "api_key_created": True, "role": "Admin", "key_expires": expires}))


if __name__ == "__main__":
    main(sys.argv[1])
