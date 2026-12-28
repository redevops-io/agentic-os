"""Read-back from the REAL business applications of the community suite (standard library only).

Each client speaks the application's own authenticated HTTP API, as an operator would, out of band from the app under test: the journey
reads what a workflow changed in Twenty, ERPNext, Chatwoot, Lago, Listmonk (and the suite's mail catcher, when it has one) and never
believes the app's own account of it.

Where the addresses and credentials come from: the suite manifest the public bootstrap writes (``suite.py`` documents the shape). A
credential is read from the manifest, or from the file the manifest names, and is never printed, logged or written to evidence.

Probes count things. A template's expected effect is "this count goes up by exactly N after approval, and not at all before it or after
a refusal", which is what ``templates.json`` declares per template.
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

TIMEOUT = 30


class CoreError(RuntimeError):
    pass


def _keys_line(path: str, name: str) -> str:
    """The value of NAME= in a dotenv keys file (the last one), read at use and never kept."""
    p = Path(path)
    if not p.is_file():
        return ""
    val = ""
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.startswith(name + "="):
            val = line[len(name) + 1:].strip()
    return val


def _secret(cfg: Dict[str, Any], key: str) -> str:
    """``key`` inline, or ``key + '_file'`` naming a file that holds it. Empty when neither is there."""
    v = cfg.get(key)
    if isinstance(v, str) and v:
        return v
    if isinstance(v, dict) and isinstance(v.get("ref"), str) and cfg.get("_keys_file"):
        return _keys_line(str(cfg["_keys_file"]), v["ref"])           # a reference into the suite's keys file (aos.suite-manifest/v1)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    f = cfg.get(key + "_file")
    if isinstance(f, str) and f and Path(f).is_file():
        return Path(f).read_text(encoding="utf-8").strip()
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def local_opener():
    """A credentialed probe must reach the selected local core without intermediaries."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class Core:
    name = "core"

    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg
        self.base = str(cfg.get("base_url") or cfg.get("url") or "").rstrip("/")
        if not self.base.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
            raise CoreError(f"{self.name}: base_url must be a loopback address, got {self.base[:60]!r}")
        self.creds = cfg.get("credentials") or {}

    def headers(self) -> Dict[str, str]:
        return {}

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Tuple[int, Any]:
        url = self.base + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        req = urllib.request.Request(url, headers={"accept": "application/json", **self.headers()})
        try:
            with local_opener().open(req, timeout=TIMEOUT) as r:
                raw = r.read()
                status = r.status
        except urllib.error.HTTPError as e:
            raw, status = e.read() or b"", e.code
        except (urllib.error.URLError, OSError) as e:
            raise CoreError(f"{self.name}: {type(e).__name__} reaching {self.base}") from None
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, None

    def ok(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        status, doc = self.get(path, params)
        if status != 200:
            raise CoreError(f"{self.name}: GET {path} answered HTTP {status}")
        return doc

    def health(self) -> str:  # an authenticated read: proves the address AND the credential
        raise NotImplementedError


class Twenty(Core):
    name = "twenty"

    def headers(self):
        k = _secret(self.creds, "api_key")
        return {"authorization": f"Bearer {k}"} if k else {}

    def health(self):
        d = self.ok("/rest/people", {"limit": 1})
        return f"people total {((d or {}).get('totalCount'))}"

    def _count(self, path: str, flt: str) -> int:
        d = self.ok(path, {"filter": flt, "limit": 200})
        data = (d or {}).get("data") or {}
        rows = next((v for v in data.values() if isinstance(v, list)), [])
        return int((d or {}).get("totalCount") or len(rows))

    def _targets(self, kind: str, target: str, rid: str) -> int:
        """Links of a note or task to a record: ``target<Target>Id`` in current Twenty, ``<target>Id`` in older versions."""
        try:
            return self._count(f"/rest/{kind}Targets", f"target{target}Id[eq]:{rid}")
        except CoreError as e:
            if "400" not in str(e):
                raise
            return self._count(f"/rest/{kind}Targets", f"{target[0].lower() + target[1:]}Id[eq]:{rid}")

    def notes_for_person(self, person_id: str) -> int:
        return self._targets("note", "Person", person_id)

    def tasks_for_person(self, person_id: str) -> int:
        return self._targets("task", "Person", person_id)

    def tasks_for_company(self, company_id: str) -> int:
        return self._targets("task", "Company", company_id)

    def notes_for_company(self, company_id: str) -> int:
        return self._targets("note", "Company", company_id)


class ERPNext(Core):
    name = "erpnext"

    def headers(self):
        k, s = _secret(self.creds, "api_key"), _secret(self.creds, "api_secret")
        return {"authorization": f"token {k}:{s}"} if k and s else {}

    def health(self):
        d = self.ok("/api/method/frappe.auth.get_logged_user")
        return f"logged in as an API user ({'yes' if (d or {}).get('message') else 'no'})"

    def count(self, doctype: str, filters: List[List[Any]]) -> int:
        d = self.ok(f"/api/resource/{urllib.parse.quote(doctype)}", {"filters": json.dumps(filters), "fields": json.dumps(["name"]), "limit_page_length": 0})
        return len((d or {}).get("data") or [])

    def comments_on(self, doctype: str, name: str) -> int:
        return self.count("Comment", [["reference_doctype", "=", doctype], ["reference_name", "=", name], ["comment_type", "=", "Comment"]])

    def docs(self, doctype: str, filters: List[List[Any]]) -> int:
        return self.count(doctype, filters)

    def cancelled(self, doctype: str, name: str) -> int:
        """1 once the document is cancelled (docstatus 2), else 0: a correction cancels the original rather than adding a document."""
        d = self.ok(f"/api/resource/{urllib.parse.quote(doctype)}/{urllib.parse.quote(str(name))}")
        return 1 if int(((d or {}).get("data") or {}).get("docstatus", 0)) == 2 else 0

    def amendments_of(self, doctype: str, name: str) -> int:
        """Submitted amendments of a document (amended_from = name, docstatus 1)."""
        return self.count(doctype, [["amended_from", "=", name], ["docstatus", "=", 1]])


class Chatwoot(Core):
    name = "chatwoot"

    def headers(self):
        k = _secret(self.creds, "api_access_token")
        return {"api_access_token": k} if k else {}

    @property
    def account(self) -> str:
        return str(self.cfg.get("account_id") or 1)

    def health(self):
        d = self.ok("/api/v1/profile")
        return f"profile has {len((d or {}).get('accounts') or [])} account(s)"

    def _messages(self, conversation_id: str) -> List[Dict[str, Any]]:
        d = self.ok(f"/api/v1/accounts/{self.account}/conversations/{conversation_id}/messages")
        return list((d or {}).get("payload") or [])

    def outgoing_messages(self, conversation_id: str) -> int:
        return sum(1 for m in self._messages(conversation_id) if m.get("message_type") in (1, "outgoing") and not m.get("private"))

    def private_notes(self, conversation_id: str) -> int:
        return sum(1 for m in self._messages(conversation_id) if m.get("private"))

    def outgoing_to_contact(self, email: str) -> int:
        """Outgoing, non-private messages in EVERY conversation of the contact with this address: a send may go to an open
        conversation in the sending inbox or open a new one, so no single conversation id is the place to look."""
        found = self.ok(f"/api/v1/accounts/{self.account}/contacts/search", {"q": email})
        n = 0
        for c in [c for c in (found or {}).get("payload") or [] if isinstance(c, dict) and c.get("email") == email]:
            convs = self.ok(f"/api/v1/accounts/{self.account}/contacts/{c['id']}/conversations")
            for conv in (convs or {}).get("payload") or []:
                n += self.outgoing_messages(conv["id"])
        return n


class Lago(Core):
    name = "lago"

    def headers(self):
        k = _secret(self.creds, "api_key")
        return {"authorization": f"Bearer {k}"} if k else {}

    def health(self):
        d = self.ok("/api/v1/customers", {"per_page": 1})
        return f"customers total {((d or {}).get('meta') or {}).get('total_count')}"

    def overdue_invoices(self, external_customer_id: str = "") -> int:
        p: Dict[str, Any] = {"payment_overdue": "true", "per_page": 100}
        if external_customer_id:
            p["external_customer_id"] = external_customer_id
        return len((self.ok("/api/v1/invoices", p) or {}).get("invoices") or [])


class Listmonk(Core):
    name = "listmonk"

    def headers(self):
        u, t = _secret(self.creds, "username"), _secret(self.creds, "token")
        if not (u and t):
            u, t = _secret(self.creds, "user"), _secret(self.creds, "password")
        return {"authorization": "Basic " + base64.b64encode(f"{u}:{t}".encode()).decode()} if u and t else {}

    def health(self):
        d = self.ok("/api/lists", {"per_page": 1})
        return f"lists total {((d or {}).get('data') or {}).get('total')}"

    def campaigns(self, name_contains: str = "") -> int:
        d = self.ok("/api/campaigns", {"per_page": "all"})
        rows = ((d or {}).get("data") or {}).get("results") or []
        return sum(1 for c in rows if name_contains.lower() in str(c.get("name", "")).lower())


class Mailpit(Core):
    """The suite's SMTP catcher, when it has one: what was really SENT by e-mail (Listmonk, Chatwoot e-mail channel, ERPNext)."""
    name = "mail"

    def health(self):
        d = self.ok("/api/v1/messages", {"limit": 1})
        return f"messages total {(d or {}).get('total')}"

    def messages_to(self, address: str) -> int:
        d = self.ok("/api/v1/search", {"query": f"to:{address}", "limit": 200})
        return int((d or {}).get("messages_count") or len((d or {}).get("messages") or []))


CLIENTS = {"twenty": Twenty, "erpnext": ERPNext, "chatwoot": Chatwoot, "lago": Lago, "listmonk": Listmonk, "mail": Mailpit}
#: the five cores the workflows profile must hold (the mail catcher is optional)
REQUIRED_CORES = ("twenty", "erpnext", "chatwoot", "lago", "listmonk")


def clients(manifest: Dict[str, Any]) -> Dict[str, Core]:
    apps = manifest.get("apps") or {}
    out: Dict[str, Core] = {}
    for name, cls in CLIENTS.items():
        if isinstance(apps.get(name), dict):
            out[name] = cls(apps[name])
    return out


def dig(doc: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(doc, dict) or part not in doc:
            return None
        doc = doc[part]
    return doc


def resolve(arg: Any, manifest: Dict[str, Any]) -> Any:
    """A probe argument: ``"$seed.twenty.lead_person_id"`` is read from the manifest; lists and dicts are resolved inside."""
    if isinstance(arg, str) and arg.startswith("$"):
        v = dig(manifest, arg[1:])
        if v is None:
            raise CoreError(f"the suite manifest has no {arg[1:]}")
        return v
    if isinstance(arg, list):
        return [resolve(x, manifest) for x in arg]
    if isinstance(arg, dict):
        return {k: resolve(v, manifest) for k, v in arg.items()}
    return arg


def run_probe(probe: Dict[str, Any], cs: Dict[str, Core], manifest: Dict[str, Any]) -> int:
    core = cs.get(probe["core"])
    if core is None:
        raise CoreError(f"no {probe['core']} in the suite manifest")
    fn: Callable[..., int] = getattr(core, probe["probe"], None)  # type: ignore[assignment]
    if fn is None:
        raise CoreError(f"{probe['core']} has no probe {probe['probe']}")
    args = resolve(probe.get("args", []), manifest)
    return int(fn(*args))


def snapshot(probes: List[Dict[str, Any]], cs: Dict[str, Core], manifest: Dict[str, Any]) -> Dict[str, Any]:
    """{probe id: count} or {probe id: "error: ..."}; never raises."""
    out: Dict[str, Any] = {}
    for p in probes:
        try:
            out[p["id"]] = run_probe(p, cs, manifest)
        except Exception as e:  # noqa: BLE001 - recorded
            out[p["id"]] = f"error: {e}"[:200]
    return out
