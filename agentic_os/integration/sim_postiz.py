"""A Postiz-shaped simulator for the fast qualification tier (workflow W3): channels, an upload, posts (draft or scheduled) and the month calendar, over ONE SQLite
file so a second process, or the same one after a restart, sees what the first did.

A SIMULATOR, not Postiz. It implements the routes ``governed_writes.media.PostizClient`` calls (``/public/v1/integrations``, ``/upload``, ``/posts``) with the shapes
that client's own tests use; nothing here is Postiz's real behaviour beyond that, and an item that only ran against it is **fixture-tested**.

Faults are armed in the file and consumed atomically, as in ``sim.py``:

* ``timeout_after_accept``   the post is stored and the caller sees a read timeout (an AMBIGUOUS outcome: the effect exists, nobody was told);
* ``timeout_before_accept``  nothing is stored and the caller sees a connection error (a definite "did not happen");
* ``timeout_lost``           nothing is stored and the caller sees a READ timeout (an ambiguous outcome that turns out to be absent: a reconcile finds no trace);
* ``reject``                 a 422 and nothing stored;
* ``unnamed``                the post is stored and answered with an empty 201 (older Postiz builds do not name the post).
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Callable, Dict, List, Mapping, Optional

import httpx

from ._sqlite import SqliteFile

_SCHEMA = """
CREATE TABLE IF NOT EXISTS channels(id TEXT PRIMARY KEY, name TEXT NOT NULL, identifier TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS uploads(id TEXT PRIMARY KEY, path TEXT NOT NULL, name TEXT NOT NULL, media_type TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS posts(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, state TEXT NOT NULL, publish_date TEXT NOT NULL, channel TEXT NOT NULL, content TEXT NOT NULL,
  image TEXT NOT NULL, created REAL NOT NULL, published_at REAL);
CREATE TABLE IF NOT EXISTS credentials(secret TEXT PRIMARY KEY, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS faults(target TEXT PRIMARY KEY, mode TEXT NOT NULL, remaining INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(seq INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT NOT NULL, outcome TEXT NOT NULL, at REAL NOT NULL);
"""

FAULTS = ("timeout_after_accept", "timeout_before_accept", "timeout_lost", "reject", "unnamed")
BASE = "http://postiz.invalid/public/v1"


def _multipart_file(body: bytes, content_type: str) -> tuple:
    """(filename, media_type, bytes) of the one file part of a multipart/form-data body."""
    marker = "boundary="
    boundary = content_type.split(marker, 1)[1].split(";")[0].strip().strip('"').encode() if marker in content_type else b""
    for part in body.split(b"--" + boundary):
        head, sep, rest = part.partition(b"\r\n\r\n")
        if not sep or b"filename=" not in head:
            continue
        name = head.split(b'filename="', 1)[1].split(b'"', 1)[0].decode("utf-8", "replace")
        ctype = ""
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-type:"):
                ctype = line.split(b":", 1)[1].strip().decode()
        return name, ctype, rest[:-2] if rest.endswith(b"\r\n") else rest
    raise ValueError("no file part")


class PostizSim:
    def __init__(self, path: str, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._db = SqliteFile(path, _SCHEMA, what="postiz simulator")

    def close(self) -> None:
        self._db.close()

    # ── set-up and faults ────────────────────────────────────────────────────────────────────────────
    def add_credential(self, secret: str) -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO credentials(secret, revoked) VALUES(?, 0)", (secret,))

    def revoke_credential(self, secret: str) -> None:
        with self._db.tx() as c:
            c.execute("UPDATE credentials SET revoked=1 WHERE secret=?", (secret,))

    def add_channel(self, channel_id: str, name: str, identifier: str, *, disabled: bool = False) -> None:
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO channels(id,name,identifier,disabled) VALUES(?,?,?,?)", (channel_id, name, identifier, int(disabled)))

    def arm_fault(self, mode: str, count: int = 1, target: str = "posts") -> None:
        if mode not in FAULTS:
            raise ValueError(mode)
        with self._db.tx() as c:
            c.execute("INSERT OR REPLACE INTO faults(target,mode,remaining) VALUES(?,?,?)", (target, mode, count))

    def _take_fault(self, c: Any, target: str) -> str:
        r = c.execute("SELECT mode, remaining FROM faults WHERE target=?", (target,)).fetchone()
        if r is None or r["remaining"] <= 0:
            return ""
        c.execute("UPDATE faults SET remaining=remaining-1 WHERE target=?", (target,))
        return r["mode"]

    # ── what a test inspects ─────────────────────────────────────────────────────────────────────────
    def posts(self) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM posts ORDER BY seq")]
        return [{**r, "image": json.loads(r["image"])} for r in rows]

    def uploads(self) -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM uploads ORDER BY at, id")]

    def attempts(self, route: str = "") -> List[Dict[str, Any]]:
        with self._db.tx() as c:
            q, a = ("SELECT * FROM attempts WHERE route=? ORDER BY seq", (route,)) if route else ("SELECT * FROM attempts ORDER BY seq", ())
            return [dict(r) for r in c.execute(q, a)]

    def publish_due(self, now: Optional[float] = None) -> List[str]:
        """What Postiz itself does at the scheduled time: every QUEUE post whose date has come becomes PUBLISHED. Returns the ids."""
        import datetime as _dt
        now = self.clock() if now is None else now
        out = []
        with self._db.tx() as c:
            for r in c.execute("SELECT id, publish_date FROM posts WHERE state='QUEUE'").fetchall():
                at = _dt.datetime.fromisoformat(r["publish_date"].replace("Z", "+00:00")).timestamp()
                if at <= now:
                    c.execute("UPDATE posts SET state='PUBLISHED', published_at=? WHERE id=?", (now, r["id"]))
                    out.append(r["id"])
        return out

    # ── the HTTP surface ─────────────────────────────────────────────────────────────────────────────
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/public/v1")
        with self._db.tx() as c:
            row = c.execute("SELECT revoked FROM credentials WHERE secret=?", (request.headers.get("authorization", ""),)).fetchone()
            if row is None or row["revoked"]:
                c.execute("INSERT INTO attempts(route,outcome,at) VALUES(?,?,?)", (path, "unauthorized", self.clock()))
                return httpx.Response(401, json={"error": "invalid api key"})
        if path == "/integrations" and request.method == "GET":
            with self._db.tx() as c:
                rows = [dict(r) for r in c.execute("SELECT * FROM channels ORDER BY id")]
            return httpx.Response(200, json=[{"id": r["id"], "name": r["name"], "identifier": r["identifier"], "disabled": bool(r["disabled"])} for r in rows])
        if path == "/upload" and request.method == "POST":
            return self._upload(request)
        if path == "/posts" and request.method == "GET":
            with self._db.tx() as c:
                rows = [dict(r) for r in c.execute("SELECT * FROM posts ORDER BY seq")]
            return httpx.Response(200, json={"posts": [{"id": r["id"], "state": r["state"], "publishDate": r["publish_date"], "integration": {"id": r["channel"]},
                                                        "content": r["content"], "image": json.loads(r["image"])} for r in rows]})
        if path == "/posts" and request.method == "POST":
            return self._create(request)
        return httpx.Response(404, json={})

    def _upload(self, request: httpx.Request) -> httpx.Response:
        try:
            name, ctype, data = _multipart_file(request.read(), request.headers.get("content-type", ""))
        except ValueError:
            return httpx.Response(400, json={"error": "no file"})
        uid = uuid.uuid4().hex[:12]
        with self._db.tx() as c:
            c.execute("INSERT INTO uploads(id,path,name,media_type,sha256,bytes,at) VALUES(?,?,?,?,?,?,?)",
                      (uid, f"http://postiz.invalid/uploads/{uid}", name, ctype, hashlib.sha256(data).hexdigest(), len(data), self.clock()))
            c.execute("INSERT INTO attempts(route,outcome,at) VALUES(?,?,?)", ("/upload", "stored", self.clock()))
        return httpx.Response(201, json={"id": uid, "path": f"http://postiz.invalid/uploads/{uid}"})

    def _create(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        post = (body.get("posts") or [{}])[0]
        channel = str((post.get("integration") or {}).get("id") or "")
        fault, response = "", None
        with self._db.tx() as c:
            fault = self._take_fault(c, "posts")
            if fault in ("timeout_before_accept", "timeout_lost"):
                c.execute("INSERT INTO attempts(route,outcome,at) VALUES(?,?,?)", ("/posts", fault, self.clock()))
            elif fault == "reject":
                c.execute("INSERT INTO attempts(route,outcome,at) VALUES(?,?,?)", ("/posts", "rejected", self.clock()))
                response = httpx.Response(422, json={"error": "refused"})
            else:
                ch = c.execute("SELECT disabled FROM channels WHERE id=?", (channel,)).fetchone()
                if ch is None or ch["disabled"] or body.get("type") not in ("draft", "schedule"):
                    c.execute("INSERT INTO attempts(route,outcome,at) VALUES(?,?,?)", ("/posts", "rejected", self.clock()))
                    response = httpx.Response(400, json={"error": "bad request"})
                else:
                    pid = "post_" + uuid.uuid4().hex[:12]
                    value = (post.get("value") or [{}])[0]
                    c.execute("INSERT INTO posts(id,state,publish_date,channel,content,image,created) VALUES(?,?,?,?,?,?,?)",
                              (pid, "QUEUE" if body["type"] == "schedule" else "DRAFT", str(body.get("date") or ""), channel, str(value.get("content") or ""),
                               json.dumps(value.get("image") or []), self.clock()))
                    c.execute("INSERT INTO attempts(route,outcome,at) VALUES(?,?,?)", ("/posts", "accepted", self.clock()))
                    response = httpx.Response(201, content=b"") if fault == "unnamed" else httpx.Response(201, json=[{"postId": pid, "integration": channel}])
                    if fault == "timeout_after_accept":
                        response = None
        if fault == "timeout_before_accept":
            raise httpx.ConnectError("connection refused before the request was read", request=request)
        if fault in ("timeout_after_accept", "timeout_lost"):
            raise httpx.ReadTimeout("read timed out" + (" after Postiz accepted the post" if fault == "timeout_after_accept" else ""), request=request)
        return response
