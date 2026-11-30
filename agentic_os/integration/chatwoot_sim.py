"""A Chatwoot SIMULATOR for the fast qualification tier of workflow W2: conversations, messages (incoming, outgoing and private notes), assignment, status, the documented
webhook delivery and the Application API shapes the adapter uses, over one SQLite file. FIXTURE only; never a real Chatwoot.

What it reproduces (as documented at developers.chatwoot.com / the user guide, read 2026-11-30): ``api_access_token`` authentication; ``POST /api/v1/accounts/{a}/conversations/{c}/messages``
(``content``, ``message_type``, ``private``, ``template_params``); ``.../toggle_status``; ``.../assignments``; ``GET .../messages``; the ``message_created`` webhook payload (message fields,
``sender``, ``conversation`` with ``channel``, ``inbox``, ``account``) signed ``X-Chatwoot-Signature: sha256=HMAC-SHA256(secret, "<X-Chatwoot-Timestamp>.<raw body>")`` with
``X-Chatwoot-Delivery``. What it does NOT reproduce is anything not stated in those pages: whether a real Chatwoot echoes ``echo_id`` or ``content_attributes`` back (``echo_returns``
switches the simulator between both behaviours so the adapter's reconcile is tested against each), retry behaviour, rate limits and enterprise-gated channel features.

Identifiers are synthetic (``example.invalid`` and the 555-01xx telephone block).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

from ._sqlite import SqliteFile
from .sim import FAULTS, SimRejected, SimServerError, SimTimeout

#: Chatwoot channel class -> what the inbox is called in this product
CHANNEL_CLASSES = {"whatsapp": "Channel::Whatsapp", "messenger": "Channel::FacebookPage", "instagram": "Channel::Instagram", "telegram": "Channel::Telegram",
                   "email": "Channel::Email", "web": "Channel::WebWidget", "sms": "Channel::Sms"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens(secret TEXT PRIMARY KEY, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS conversations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, account INTEGER NOT NULL, inbox_id INTEGER NOT NULL, channel TEXT NOT NULL, contact TEXT NOT NULL, source_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', assignee_id INTEGER, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, account INTEGER NOT NULL, conversation_id INTEGER NOT NULL, message_type TEXT NOT NULL, private INTEGER NOT NULL DEFAULT 0, content TEXT NOT NULL,
  echo_id TEXT NOT NULL DEFAULT '', attrs TEXT NOT NULL DEFAULT '{}', template TEXT NOT NULL DEFAULT '', sender_type TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS webhook_queue(seq INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS faults(target TEXT PRIMARY KEY, mode TEXT NOT NULL, remaining INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(seq INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT NOT NULL, conversation_id INTEGER NOT NULL, outcome TEXT NOT NULL, at REAL NOT NULL);
"""


def sign_delivery(secret: str, body: bytes, *, ts: Optional[int] = None, delivery_id: str = "") -> Dict[str, str]:
    """The headers Chatwoot sends with a signed webhook: ``X-Chatwoot-Timestamp``, ``X-Chatwoot-Signature`` and (when it has one) ``X-Chatwoot-Delivery``."""
    t = str(int(time.time()) if ts is None else int(ts))
    sig = "sha256=" + hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
    h = {"x-chatwoot-timestamp": t, "x-chatwoot-signature": sig, "content-type": "application/json"}
    if delivery_id:
        h["x-chatwoot-delivery"] = delivery_id
    return h


class ChatwootSim:
    def __init__(self, path: str, *, clock=time.time, echo_returns: str = "both") -> None:
        """``echo_returns``: ``both`` (a message carries ``echo_id`` and ``content_attributes``), ``echo_id``, ``attrs`` or ``none`` (neither is returned)."""
        self.clock, self.echo_returns = clock, echo_returns
        self._db = SqliteFile(path, _SCHEMA, what="chatwoot simulator")

    def close(self) -> None:
        self._db.close()

    # ── setup, faults ────────────────────────────────────────────────────────────────────────────────
    def add_token(self, secret: str) -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO tokens(secret,revoked) VALUES(?,0)", (secret,))

    def revoke_token(self, secret: str) -> None:
        with self._db.tx() as c:
            c.execute("UPDATE tokens SET revoked=1 WHERE secret=?", (secret,))

    def arm_fault(self, mode: str, count: int = 1) -> None:
        if mode not in FAULTS:
            raise ValueError(mode)
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO faults(target,mode,remaining) VALUES('write',?,?)", (mode, count))

    def clear_faults(self) -> None:
        with self._db.tx() as c:
            c.execute("DELETE FROM faults")

    def open_conversation(self, *, account: int = 1, inbox_id: int = 1, channel: str = "whatsapp", name: str = "Pat Example", email: str = "", phone: str = "",
                          source_id: str = "", identifier: str = "") -> int:
        contact = {"name": name, "email": email, "phone_number": phone, "identifier": identifier}
        with self._db.tx() as c:
            return int(c.execute("INSERT INTO conversations(account,inbox_id,channel,contact,source_id,created) VALUES(?,?,?,?,?,?)",
                                 (account, inbox_id, CHANNEL_CLASSES[channel], json.dumps(contact, sort_keys=True), source_id, self.clock())).lastrowid)

    # ── the webhook payload (documented shape) ───────────────────────────────────────────────────────
    @staticmethod
    def contact_id(contact: Mapping[str, Any], source_id: str) -> int:
        """A contact keeps its id across conversations (as in Chatwoot): derived from what identifies it here."""
        key = contact.get("phone_number") or contact.get("email") or source_id or contact.get("identifier") or contact.get("name") or ""
        return 1000 + int(hashlib.sha256(str(key).encode()).hexdigest()[:6], 16) % 90000

    def _event(self, c, mid: int) -> Dict[str, Any]:
        m = c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        v = c.execute("SELECT * FROM conversations WHERE id=?", (m["conversation_id"],)).fetchone()
        contact = json.loads(v["contact"])
        cid = self.contact_id(contact, v["source_id"])
        sender = ({"id": cid, "name": contact["name"], "email": contact["email"] or None, "phone_number": contact["phone_number"] or None,
                   "identifier": contact["identifier"] or None, "type": "contact"} if m["sender_type"] == "contact" else {"id": 7, "name": "Agent", "type": "user"})
        return {"event": "message_created", "id": m["id"], "content": m["content"], "created_at": int(m["created"]), "message_type": m["message_type"],
                "content_type": "text", "content_attributes": json.loads(m["attrs"]), "source_id": None, "private": bool(m["private"]), "sender": sender,
                "account": {"id": m["account"], "name": "Acme"}, "inbox": {"id": v["inbox_id"], "name": f"inbox-{v['inbox_id']}"},
                "conversation": {"id": v["id"], "inbox_id": v["inbox_id"], "channel": v["channel"], "status": v["status"],
                                 "contact_inbox": {"contact_id": cid, "inbox_id": v["inbox_id"], "source_id": v["source_id"]},
                                 "meta": {"sender": {"id": cid, "name": contact["name"], "email": contact["email"] or None, "phone_number": contact["phone_number"] or None,
                                                     "identifier": contact["identifier"] or None, "type": "contact"},
                                          "assignee": {"id": v["assignee_id"]} if v["assignee_id"] else None}}}

    def inbound(self, conversation_id: int, text: str, *, at: Optional[float] = None) -> Dict[str, Any]:
        """The customer wrote. The message is stored and its ``message_created`` event is queued (and returned)."""
        with self._db.tx() as c:
            v = c.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
            mid = c.execute("INSERT INTO messages(account,conversation_id,message_type,private,content,sender_type,created) VALUES(?,?,?,?,?,?,?)",
                            (v["account"], conversation_id, "incoming", 0, text, "contact", self.clock() if at is None else at)).lastrowid
            ev = self._event(c, mid)
            c.execute("INSERT INTO webhook_queue(body) VALUES(?)", (json.dumps(ev, sort_keys=True),))
        return ev

    def agent_reply(self, conversation_id: int, text: str) -> Dict[str, Any]:
        """A person answered in the Chatwoot dashboard (not through this product)."""
        with self._db.tx() as c:
            v = c.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
            mid = c.execute("INSERT INTO messages(account,conversation_id,message_type,private,content,sender_type,created) VALUES(?,?,?,?,?,?,?)",
                            (v["account"], conversation_id, "outgoing", 0, text, "user", self.clock())).lastrowid
            ev = self._event(c, mid)
            c.execute("INSERT INTO webhook_queue(body) VALUES(?)", (json.dumps(ev, sort_keys=True),))
        return ev

    def drain(self, secret: str, *, ts: Optional[int] = None) -> List[Tuple[bytes, Dict[str, str]]]:
        """The queued events as signed deliveries (body, headers), each once. Chatwoot signs ``payload.to_json``: here the exact bytes sent."""
        out = []
        with self._db.tx() as c:
            for r in c.execute("SELECT seq, body FROM webhook_queue WHERE delivered=0 ORDER BY seq").fetchall():
                body = r["body"].encode()
                out.append((body, sign_delivery(secret, body, ts=ts, delivery_id=f"dlv-{r['seq']}")))
                c.execute("UPDATE webhook_queue SET delivered=1 WHERE seq=?", (r["seq"],))
        return out

    # ── the Application API ──────────────────────────────────────────────────────────────────────────
    def _auth(self, c, token: str) -> None:
        r = c.execute("SELECT revoked FROM tokens WHERE secret=?", (token,)).fetchone()
        if r is None or r["revoked"]:
            raise SimRejected(401, "invalid or revoked api_access_token")

    def _take_fault(self, c) -> str:
        r = c.execute("SELECT mode, remaining FROM faults WHERE target='write'").fetchone()
        if r is None or r["remaining"] <= 0:
            return ""
        c.execute("UPDATE faults SET remaining=remaining-1 WHERE target='write'")
        return r["mode"]

    def _write(self, token: str, op: str, account: int, conv_id: int, body) -> Dict[str, Any]:
        """One mutating call: authentication, an armed fault (consumed even when it makes the call fail), the work, the attempt log."""
        fault, exc, out = "", None, None
        with self._db.tx() as c:
            try:
                self._auth(c, token)
                v = c.execute("SELECT * FROM conversations WHERE id=? AND account=?", (conv_id, account)).fetchone()
                if v is None:
                    raise SimRejected(404, "no such conversation")
            except SimRejected as e:
                exc = e
            if exc is None:
                fault = self._take_fault(c)
                if fault == "timeout_before_accept":
                    c.execute("INSERT INTO attempts(op,conversation_id,outcome,at) VALUES(?,?,?,?)", (op, conv_id, "timeout_before_accept", self.clock()))
                elif fault == "reject":
                    exc = SimRejected(422, "rejected")
                    c.execute("INSERT INTO attempts(op,conversation_id,outcome,at) VALUES(?,?,?,?)", (op, conv_id, "rejected", self.clock()))
                else:
                    out = body(c, v)
                    c.execute("INSERT INTO attempts(op,conversation_id,outcome,at) VALUES(?,?,?,?)", (op, conv_id, "accepted", self.clock()))
        if exc is not None:
            raise exc
        if fault in ("timeout_before_accept", "timeout_after_accept"):
            raise SimTimeout(fault)
        if fault == "server_error_after_accept":
            raise SimServerError("502")
        return out

    def create_message(self, *, token: str, account: int, conversation_id: int, content: str, private: bool, echo_id: str = "", attrs: Optional[Mapping[str, Any]] = None,
                     template: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        def body(c, v):
            mid = c.execute("INSERT INTO messages(account,conversation_id,message_type,private,content,echo_id,attrs,template,sender_type,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (account, conversation_id, "outgoing", 1 if private else 0, content, echo_id, json.dumps(dict(attrs or {}), sort_keys=True),
                             json.dumps(dict(template or {}), sort_keys=True) if template else "", "user", self.clock())).lastrowid
            c.execute("INSERT INTO webhook_queue(body) VALUES(?)", (json.dumps(self._event(c, mid), sort_keys=True),))
            return {"id": mid, "content": content, "private": private}
        return self._write(token, "note" if private else "message", account, conversation_id, body)

    def toggle_status(self, *, token: str, account: int, conversation_id: int, status: str) -> Dict[str, Any]:
        def body(c, v):
            if status not in ("open", "resolved", "pending", "snoozed"):
                raise SimRejected(422, "bad status")
            c.execute("UPDATE conversations SET status=? WHERE id=?", (status, conversation_id))
            return {"meta": {}, "payload": {"success": True, "current_status": status, "conversation_id": conversation_id}}
        return self._write(token, "status", account, conversation_id, body)

    def assign(self, *, token: str, account: int, conversation_id: int, assignee_id: int) -> Dict[str, Any]:
        def body(c, v):
            c.execute("UPDATE conversations SET assignee_id=? WHERE id=?", (assignee_id, conversation_id))
            return {"id": assignee_id}
        return self._write(token, "assign", account, conversation_id, body)

    def read_conversation(self, *, token: str, account: int, conversation_id: int) -> Dict[str, Any]:
        with self._db.tx() as c:
            self._auth(c, token)
            v = c.execute("SELECT * FROM conversations WHERE id=? AND account=?", (conversation_id, account)).fetchone()
            if v is None:
                raise SimRejected(404, "no such conversation")
            return {"id": v["id"], "status": v["status"], "inbox_id": v["inbox_id"], "meta": {"assignee": {"id": v["assignee_id"]} if v["assignee_id"] else None}}

    def read_messages(self, *, token: str, account: int, conversation_id: int) -> Dict[str, Any]:
        with self._db.tx() as c:
            self._auth(c, token)
            if c.execute("SELECT 1 FROM conversations WHERE id=? AND account=?", (conversation_id, account)).fetchone() is None:
                raise SimRejected(404, "no such conversation")
            rows = c.execute("SELECT * FROM messages WHERE conversation_id=? ORDER BY id", (conversation_id,)).fetchall()
        out = []
        for m in rows:
            d = {"id": m["id"], "content": m["content"], "message_type": 0 if m["message_type"] == "incoming" else 1, "private": bool(m["private"])}
            if self.echo_returns in ("both", "echo_id") and m["echo_id"]:
                d["echo_id"] = m["echo_id"]
            if self.echo_returns in ("both", "attrs"):
                d["content_attributes"] = json.loads(m["attrs"])
            out.append(d)
        return {"meta": {}, "payload": out}

    # ── inspection for tests ─────────────────────────────────────────────────────────────────────────
    def messages(self, conversation_id: Optional[int] = None, *, private: Optional[bool] = None, outgoing: Optional[bool] = None) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM messages ORDER BY id")]
        return [r for r in rows if (conversation_id is None or r["conversation_id"] == conversation_id) and (private is None or bool(r["private"]) == private)
                and (outgoing is None or (r["message_type"] == "outgoing") == outgoing)]

    def conversation(self, conversation_id: int) -> Dict[str, Any]:
        with self._db.tx() as c:
            return dict(c.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone())

    def attempts(self) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM attempts ORDER BY seq")]


def handle_http(sim: ChatwootSim, method: str, target: str, headers: Mapping[str, str], body: bytes) -> Tuple[int, Dict[str, Any]]:
    """The Application API subset, as a pure function of the request."""
    path = urlparse(target).path.rstrip("/").split("/")
    h = {k.lower(): v for k, v in headers.items()}
    token = h.get("api_access_token", "")
    try:
        data = json.loads(body.decode() or "{}") if body else {}
    except ValueError:
        return 400, {"error": "bad json"}
    try:
        # /api/v1/accounts/{a}/conversations/{c}[/messages|/toggle_status|/assignments]
        if len(path) >= 7 and path[1:4] == ["api", "v1", "accounts"] and path[5] == "conversations" and path[4].isdigit() and path[6].isdigit():
            a, cid, tail = int(path[4]), int(path[6]), path[7] if len(path) > 7 else ""
            if method == "POST" and tail == "messages":
                made = sim.create_message(token=token, account=a, conversation_id=cid, content=str(data.get("content", "")), private=bool(data.get("private", False)),
                                        echo_id=str(data.get("echo_id", "")), attrs=data.get("content_attributes") or {}, template=data.get("template_params"))
                return 200, made
            if method == "POST" and tail == "toggle_status":
                return 200, sim.toggle_status(token=token, account=a, conversation_id=cid, status=str(data.get("status", "")))
            if method == "POST" and tail == "assignments":
                return 200, sim.assign(token=token, account=a, conversation_id=cid, assignee_id=int(data.get("assignee_id", 0)))
            if method == "GET" and tail == "messages":
                return 200, sim.read_messages(token=token, account=a, conversation_id=cid)
            if method == "GET" and tail == "":
                return 200, sim.read_conversation(token=token, account=a, conversation_id=cid)
    except SimRejected as e:
        return e.status, {"error": e.reason}
    except SimTimeout:
        return 504, {"error": "gateway timeout"}
    except SimServerError:
        return 502, {"error": "bad gateway"}
    return 404, {"error": "not found"}


def serve(sim: ChatwootSim, host: str = "127.0.0.1", port: int = 0) -> Tuple[ThreadingHTTPServer, threading.Thread]:
    """The simulator on a loopback socket (``port=0`` picks a free one). Loopback only."""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("the simulator listens on loopback only")

    class _H(BaseHTTPRequestHandler):
        def _do(self) -> None:
            n = int(self.headers.get("content-length", "0") or 0)
            status, out = handle_http(sim, self.command, self.path, dict(self.headers), self.rfile.read(n) if n else b"")
            raw = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = _do

        def log_message(self, *a: Any) -> None:
            pass

    srv = ThreadingHTTPServer((host, port), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t
