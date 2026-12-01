"""Shared pieces of the real-service tier harness: the evidence recorder, the throwaway-state loader, an independent reader of Twenty's database, a loopback
fault proxy. Nothing here imports the product's adapters: what a check reads back is read by code that is not the code under test.

The evidence file lists, for every check, WHAT RAN AGAINST A REAL SERVICE and what was simulated. A check that touched only a simulator is never recorded here.
"""
from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

PROJECT = os.environ.get("AOSREAL_PROJECT", "aosreal")      # the compose project of this run (the VibeXGen run is `aosvx`)


class Evidence:
    def __init__(self, area: str, service: str) -> None:
        self.area, self.service = area, service
        self.checks: List[Dict[str, Any]] = []
        self.facts: Dict[str, Any] = {}
        self.differences: List[Dict[str, str]] = []
        self.started = time.time()

    def check(self, cid: str, ok: bool, detail: Any = "", *, ran_against: Optional[List[str]] = None, simulated: Optional[List[str]] = None, operations: str = "") -> bool:
        row = {"id": cid, "ok": bool(ok), "operations": operations, "ran_against_real_service": ran_against or [], "simulated": simulated or [], "detail": str(detail)[:400]}
        self.checks.append(row)
        print(("PASS  " if ok else "FAIL  ") + cid + ("" if ok else f"   [{str(detail)[:300]}]"), flush=True)
        return bool(ok)

    def fact(self, key: str, value: Any) -> None:
        self.facts[key] = value

    def difference(self, topic: str, simulator_did: str, real_did: str, fixed: str) -> None:
        self.differences.append({"topic": topic, "first_simulator_or_adapter": simulator_did, "real_service": real_did, "fixed_in": fixed})

    def summary(self) -> Dict[str, Any]:
        return {"area": self.area, "service": self.service, "passed": sum(c["ok"] for c in self.checks), "total": len(self.checks), "facts": self.facts,
                "differences": self.differences, "checks": self.checks, "seconds": round(time.time() - self.started, 1)}

    def save(self, path: str) -> None:
        with open(path, "w") as f:
            json.dump(self.summary(), f, indent=1, default=str)


def state(name: str) -> Dict[str, Any]:
    """The throwaway state run.sh wrote (``$AOSREAL_STATE/<name>.json``): URLs, ports, generated credentials. Never copied into evidence."""
    with open(os.path.join(os.environ["AOSREAL_STATE"], f"{name}.json")) as f:
        return json.load(f)


def sh(args: List[str], *, inp: Optional[str] = None, timeout: int = 120) -> str:
    """Run a docker command, only ever against a container of this project (``aosreal-...``): anything else is refused."""
    if args[:2] == ["docker", "exec"]:
        names = [a for a in args[2:] if a.startswith(PROJECT + "-")]
        if not names:
            raise RuntimeError("refusing: docker exec on a container that is not part of project aosreal")
    r = subprocess.run(args, input=inp, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:4])}... failed: {r.stderr.strip()[:300]}")
    return r.stdout


class TwentyDb:
    """Reads Twenty's own Postgres (the container of this project) through ``psql``: independent of the REST API and of every adapter."""

    def __init__(self) -> None:
        self.container = f"{PROJECT}-tw-db-1"
        self.schema = self.q("select schema_name from information_schema.schemata where schema_name like 'workspace_%' limit 1").strip()

    def q(self, sql: str) -> str:
        return sh(["docker", "exec", self.container, "psql", "-U", "postgres", "-d", "default", "-At", "-F", "|", "-c", sql])

    def people(self, like: str = "%@example.invalid") -> List[Dict[str, str]]:
        out = self.q(f'select id,"nameFirstName","nameLastName","emailsPrimaryEmail","phonesPrimaryPhoneNumber","phonesPrimaryPhoneCallingCode","deletedAt" '
                     f"from {self.schema}.person where \"emailsPrimaryEmail\" ilike '{like}' order by \"createdAt\"")
        return [dict(zip(("id", "first", "last", "email", "phone", "calling", "deleted"), l.split("|"))) for l in out.splitlines() if l]

    def opportunities(self, name_like: str = "%") -> List[Dict[str, str]]:
        out = self.q(f'select id,name,stage,"pointOfContactId","deletedAt" from {self.schema}.opportunity where name ilike \'{name_like}\' order by "createdAt"')
        return [dict(zip(("id", "name", "stage", "poc", "deleted"), l.split("|"))) for l in out.splitlines() if l]

    def count(self, table: str, where: str = "true") -> int:
        return int(self.q(f"select count(*) from {self.schema}.{table} where {where}").strip())


def rest(base: str, key: str, method: str, path: str, body: Optional[dict] = None, params: Optional[dict] = None, timeout: float = 30) -> Dict[str, Any]:
    """An independent REST call (urllib, no product code). Returns status, headers and the parsed body."""
    url = base + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return {"status": r.status, "headers": {k.lower(): v for k, v in r.headers.items()}, "json": json.loads(raw) if raw else None}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            js = json.loads(raw)
        except ValueError:
            js = None
        return {"status": e.code, "headers": {k.lower(): v for k, v in e.headers.items()}, "json": js, "text": raw[:300].decode("utf-8", "replace")}


class FaultProxy:
    """A loopback TCP proxy in front of the real service, so that the CONNECTION can be broken at a chosen moment of a real call.

    modes (set ``proxy.mode``; ``proxy.count`` says for how many connections, then it returns to ``pass``):
      pass                 relay request and response
      drop_after_forward   relay the request to the service, WAIT FOR ITS ANSWER, then reset the caller's connection without relaying it: the service did the work
      drop_before_forward  accept, read the request, reset the caller's connection: the service never saw it
      delay:<seconds>      relay the request, hold the answer back for that long (a caller with a shorter timeout gives up; the service did the work)
      status_after_forward:<code>   relay the request, throw the service's answer away and answer <code> (a 5xx or 429 AFTER the service accepted: the caller must not assume it did nothing)
      status_before_forward:<code>  do not relay: answer <code> (the service never saw it)
    Every connection is logged as (method, path, mode applied, upstream status).
    """

    def __init__(self, host: str, port: int) -> None:
        self.up = (host, port)
        self.mode, self.count = "pass", 0
        self.log: List[Dict[str, Any]] = []
        self.uploads: List[bytes] = []             # the raw requests that went to an /upload path (to prove which bytes were sent)
        self.lock = threading.Lock()
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.stop = False
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def arm(self, mode: str, count: int = 1, only: str = "") -> None:
        """``only`` limits the fault to requests whose "METHOD /path-suffix" ends with it (for example ``POST /posts``); the others pass."""
        with self.lock:
            self.mode, self.count, self.only = mode, count, only

    def _take(self, method: str = "", path: str = "") -> str:
        with self.lock:
            only = getattr(self, "only", "")
            want_method, _, want_suffix = only.partition(" ")
            if self.count > 0 and self.mode != "pass" and (not only or (method == want_method and path.endswith(want_suffix))):
                self.count -= 1
                return self.mode
            return "pass"

    def close(self) -> None:
        self.stop = True
        try:
            self.sock.close()
        except OSError:
            pass

    def _accept(self) -> None:
        while not self.stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    @staticmethod
    def _read_request(c: socket.socket) -> bytes:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = c.recv(65536)
            if not chunk:
                return buf
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        n = 0
        for line in head.split(b"\r\n")[1:]:
            k, _, v = line.partition(b":")
            if k.strip().lower() == b"content-length":
                n = int(v.strip())
        while len(rest) < n:
            chunk = c.recv(65536)
            if not chunk:
                break
            rest += chunk
        return head + b"\r\n\r\n" + rest

    @staticmethod
    def _reset(c: socket.socket) -> None:
        try:
            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))     # RST, not FIN: the caller sees a broken connection
        except OSError:
            pass
        c.close()

    def _serve(self, c: socket.socket) -> None:
        try:
            req = self._read_request(c)
            if not req:
                c.close()
                return
            first = req.split(b"\r\n", 1)[0].decode("latin1").split(" ")
            mode = self._take(first[0], first[1].split("?")[0] if len(first) > 1 else "")
            if len(first) > 1 and first[1].split("?")[0].endswith("/upload"):
                with self.lock:
                    self.uploads.append(req)
            entry = {"method": first[0], "path": first[1].split("?")[0] if len(first) > 1 else "", "mode": mode, "upstream_status": None}
            if mode == "drop_before_forward":
                with self.lock:
                    self.log.append(entry)
                self._reset(c)
                return
            if mode.startswith("status_before_forward:"):
                code = int(mode.split(":", 1)[1])
                with self.lock:
                    self.log.append({**entry, "upstream_status": None})
                c.sendall(f"HTTP/1.1 {code} Injected\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
                c.close()
                return
            head, _, rest_ = req.partition(b"\r\n\r\n")
            lines = [l for l in head.split(b"\r\n") if not l.lower().startswith(b"connection:")] + [b"Connection: close"]
            req = b"\r\n".join(lines) + b"\r\n\r\n" + rest_
            u = socket.create_connection(self.up, timeout=30)
            u.sendall(req)
            resp = b""
            while True:
                chunk = u.recv(65536)
                if not chunk:
                    break
                resp += chunk
            u.close()
            try:
                entry["upstream_status"] = int(resp.split(b" ", 2)[1])
            except (IndexError, ValueError):
                pass
            with self.lock:
                self.log.append(entry)
            if mode == "drop_after_forward":
                self._reset(c)
                return
            if mode.startswith("delay:"):
                time.sleep(float(mode.split(":", 1)[1]))
            if mode.startswith("status_after_forward:"):
                resp = f"HTTP/1.1 {int(mode.split(':', 1)[1])} Injected\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
            try:
                c.sendall(resp)
            except OSError:
                pass
            c.close()
        except Exception:  # noqa: BLE001
            try:
                c.close()
            except OSError:
                pass

    def requests(self, method: str = "", path_prefix: str = "") -> List[Dict[str, Any]]:
        with self.lock:
            return [e for e in self.log if (not method or e["method"] == method) and e["path"].startswith(path_prefix)]


def which_python() -> str:
    return sys.executable


def twenty_login(st: Dict[str, Any]) -> tuple:
    """Sign in as the synthetic user through Twenty's own API: ``(gql function, access token)``."""
    base = st["base_url"]

    def gql(q: str, v: Optional[dict] = None, tok: Optional[str] = None) -> Dict[str, Any]:
        h = {"Content-Type": "application/json", "Origin": base, **({"Authorization": "Bearer " + tok} if tok else {})}
        req = urllib.request.Request(base + "/metadata", data=json.dumps({"query": q, "variables": v or {}}).encode(), headers=h)
        return json.load(urllib.request.urlopen(req, timeout=60))["data"]
    lt = gql("mutation($e:String!,$p:String!,$o:String!){getLoginTokenFromCredentials(email:$e,password:$p,origin:$o){loginToken{token}}}",
             {"e": st["email"], "p": st["password"], "o": base})["getLoginTokenFromCredentials"]["loginToken"]["token"]
    acc = gql("mutation($t:String!,$o:String!){getAuthTokensFromLoginToken(loginToken:$t,origin:$o){tokens{accessOrWorkspaceAgnosticToken{token}}}}",
              {"t": lt, "o": base})["getAuthTokensFromLoginToken"]["tokens"]["accessOrWorkspaceAgnosticToken"]["token"]
    return gql, acc


def twenty_make_key(st: Dict[str, Any], name: str) -> tuple:
    """A new Admin API key (its own rate-limit budget): ``(key id, token)``."""
    import datetime
    gql, acc = twenty_login(st)
    exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    role = next(r["id"] for r in gql("query{getRoles{id label}}", tok=acc)["getRoles"] if r["label"] == "Admin")
    kid = gql("mutation($i:CreateApiKeyInput!){createApiKey(input:$i){id}}", {"i": {"name": name, "expiresAt": exp, "roleId": role}}, tok=acc)["createApiKey"]["id"]
    return kid, gql("mutation($id:UUID!,$e:String!){generateApiKeyToken(apiKeyId:$id,expiresAt:$e){token}}", {"id": kid, "e": exp}, tok=acc)["generateApiKeyToken"]["token"]


def twenty_revoke_key(st: Dict[str, Any], kid: str) -> None:
    gql, acc = twenty_login(st)
    gql("mutation($i:RevokeApiKeyInput!){revokeApiKey(input:$i){id}}", {"i": {"id": kid}}, tok=acc)


class HookReceiver:
    """A loopback HTTP receiver for a real service's webhooks. ``routes`` maps a path to ``(provider, inbox)``: each POST goes to the product's own route function
    (``webhook_route.handle_webhook``) and the HTTP answer is its answer. Every delivery is also kept raw (headers, body, receive time) so it can be checked offline."""

    def __init__(self, port: int, routes: Dict[str, tuple]) -> None:
        import http.server
        self.deliveries: List[Dict[str, Any]] = []
        self.force: Dict[str, List[tuple]] = {}                    # path -> [(substring of the body, status)]: answer with that status instead of the route, consumed in order
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):                                      # noqa: N802
                from agentic_os.integration.webhook_route import handle_webhook
                n = int(self.headers.get("content-length", "0") or 0)
                body = self.rfile.read(n) if n else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                rec = {"path": self.path, "headers": headers, "body": body, "at": time.time(), "answered": None}
                outer.deliveries.append(rec)
                forced = outer.force.get(self.path) or []
                hit = next((f for f in forced if f[0] in body), None)
                if hit:
                    forced.remove(hit)
                    status = hit[1]
                else:
                    provider, inbox = outer.routes[self.path]
                    status = handle_webhook(inbox, provider, "POST", {}, headers, body).status
                rec["answered"] = status
                self.send_response(status)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *a):
                pass
        self.routes = routes
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def wait(self, n: int, path: str = "", timeout: float = 30.0) -> List[Dict[str, Any]]:
        t0 = time.time()
        while time.time() - t0 < timeout:
            got = [d for d in self.deliveries if not path or d["path"] == path]
            if len(got) >= n:
                return got
            time.sleep(0.1)
        return [d for d in self.deliveries if not path or d["path"] == path]

    def close(self) -> None:
        self.srv.shutdown()
