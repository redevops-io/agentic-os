#!/usr/bin/env python3
"""The external effect observer: a separate process that plays the provider and counts what reaches it.

Standard library only; it imports nothing from the product (it is started with ``-I -S``, so site-packages is not even on its path, and
``test_observer.py`` pins both). It is the only writer of its journal: every request it receives is recorded, with the idempotency key, and
fsync-ed BEFORE any reply, so a count read from the journal does not depend on what the caller saw or recorded. It does not deduplicate: a
second request with the same key is a second effect (a provider that ignores ``Idempotency-Key``). Loopback only, synthetic data only.

Two listeners:

* provider: ``POST /invoke`` (the capability-as-syscall shape of the product's HTTP operator client) and ``GET /lookup?key=`` (the read-only
  lookup a reconciliation probe uses);
* control (needs the token in ``W0_CONTROL_TOKEN``, which the runtime under test is never given): modes, release of held replies, state.

Reply modes of ``/invoke``: ``normal``; ``drop_reply`` (effect applied and recorded, connection closed without a reply); ``delay`` (reply
after ``delay_s``); ``hold`` (reply only when released, so the caller can be killed while the call is in flight); ``duplicate_reply`` (the
reply is written twice on the connection); ``reorder`` (this reply waits until a later request has been answered); ``error_after_apply`` /
``error_before_apply`` (503, with or without the effect). ``gone`` / ``back`` on the control port close and reopen the provider listener.

usage: observer.py --journal FILE --ready FILE
"""
import argparse
import hashlib
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from urllib.parse import parse_qs, urlsplit

GENESIS = "genesis"
MODES = ("normal", "drop_reply", "delay", "hold", "duplicate_reply", "reorder", "error_after_apply", "error_before_apply")
LOOKUP_MODES = ("answer", "inconclusive", "error")


def canonical(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def record_hash(prev, record):
    return hashlib.sha256(prev.encode("ascii") + b"|" + canonical(record)).hexdigest()


class Journal:
    def __init__(self, path):
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)   # an existing journal is never reused
        self.lock = threading.Lock()
        self.n = 0
        self.head = GENESIS

    def append(self, **fields):
        with self.lock:
            record = {"n": self.n + 1, "ts": time.time(), **fields, "prev": self.head}
            record["hash"] = record_hash(self.head, record)
            os.write(self.fd, canonical(record) + b"\n")
            os.fsync(self.fd)
            self.n, self.head = record["n"], record["hash"]
            return record


class Provider:
    def __init__(self, journal):
        self.journal = journal
        self.lock = threading.Lock()
        self.rules = []                 # [{"capability", "mode", "count", "delay_s"}]
        self.lookup_mode = "answer"
        self.applied = {}               # idempotency key -> [result, ...]
        self.release = threading.Event()
        self.replies = 0
        self.replied = threading.Condition()

    def mode_for(self, capability):
        with self.lock:
            for rule in self.rules:
                if rule["capability"] in ("*", capability) and rule["count"] != 0:
                    if rule["count"] > 0:
                        rule["count"] -= 1
                    return rule["mode"], rule.get("delay_s", 0.0)
        return "normal", 0.0


def make_provider_handler(provider):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, *args):
            pass

        def _send(self, status, body, copies=1):
            data = json.dumps(body).encode()
            head = (f"HTTP/1.1 {status} {'OK' if status == 200 else 'ERROR'}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n").encode()
            try:
                self.wfile.write((head + data) * copies)
                self.wfile.flush()
                return True
            except OSError:
                return False

        def _drop(self):
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        def do_POST(self):
            self.close_connection = True
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if urlsplit(self.path).path != "/invoke":
                self._send(404, {"detail": "unknown path"})
                return
            try:
                body = json.loads(raw)
                capability, inputs = str(body["capability"]), body.get("inputs") or {}
            except (ValueError, KeyError, TypeError):
                provider.journal.append(event="malformed", body_sha256=hashlib.sha256(raw).hexdigest())
                self._send(400, {"detail": "malformed"})
                return
            key = str(body.get("idempotency_key") or self.headers.get("Idempotency-Key") or "")
            mode, delay_s = provider.mode_for(capability)
            applied = mode != "error_before_apply"
            received = provider.journal.append(
                event="received", capability=capability, key=key, mission_id=str(inputs.get("_mission") or ""),
                lease_id=self.headers.get("X-W0-Lease-Id") or "", attempt=self.headers.get("X-W0-Attempt") or "",
                body_sha256=hashlib.sha256(raw).hexdigest(), mode=mode, applied=applied)
            result = {"ok": 1, "status": "ok", "provider_object_id": f"obs-{received['n']}"}
            if applied:
                with provider.lock:
                    provider.applied.setdefault(key, []).append(result)

            status, written = 200, False
            if mode == "drop_reply":
                status = 0
                self._drop()
            elif mode in ("error_after_apply", "error_before_apply"):
                status = 503
                written = self._send(503, {"detail": "synthetic provider error"})
            else:
                if mode == "delay":
                    time.sleep(delay_s)
                elif mode == "hold":
                    provider.release.wait(60)
                elif mode == "reorder":
                    with provider.replied:
                        before = provider.replies
                        provider.replied.wait_for(lambda: provider.replies > before, timeout=15)
                written = self._send(200, {"result": result}, copies=2 if mode == "duplicate_reply" else 1)
            provider.journal.append(event="replied", request=received["n"], status=status, written=written,
                                    copies=2 if mode == "duplicate_reply" else (0 if mode == "drop_reply" else 1))
            if mode != "drop_reply":
                with provider.replied:
                    provider.replies += 1
                    provider.replied.notify_all()

        def do_GET(self):
            self.close_connection = True
            url = urlsplit(self.path)
            if url.path != "/lookup":
                self._send(404, {"detail": "unknown path"})
                return
            key = (parse_qs(url.query).get("key") or [""])[0]
            mode = provider.lookup_mode
            with provider.lock:
                results = list(provider.applied.get(key, ()))
            provider.journal.append(event="lookup", key=key, mode=mode, found=len(results))
            if mode == "error":
                self._send(503, {"detail": "synthetic lookup error"})
            elif mode == "inconclusive":
                self._send(200, {"found": None})
            else:
                self._send(200, {"found": bool(results), "count": len(results), "result": results[0] if results else None})

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):                                 # HTTPServer's looks up the host name of 127.0.0.1, which can take half a minute
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):       # a caller killed mid-request is expected here
        pass


class Observer:
    def __init__(self, journal_path, token):
        self.token = token
        self.journal = Journal(journal_path)
        self.provider = Provider(self.journal)
        self.provider_port = 0
        self.provider_server = None
        self.back()
        self.control = Server(("127.0.0.1", 0), self._control_handler())
        self.control_port = self.control.server_address[1]

    def back(self):
        if self.provider_server is None:
            self.provider_server = Server(("127.0.0.1", self.provider_port), make_provider_handler(self.provider))
            self.provider_port = self.provider_server.server_address[1]
            threading.Thread(target=self.provider_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def gone(self):
        if self.provider_server is not None:
            self.provider_server.shutdown()
            self.provider_server.server_close()
            self.provider_server = None

    def state(self):
        loaded = sorted({name.split(".")[0] for name in sys.modules})
        return {"pid": os.getpid(), "records": self.journal.n, "head": self.journal.head,
                "non_stdlib_modules": [m for m in loaded if m not in sys.stdlib_module_names and m != "__main__"],
                "site_packages_on_path": any("site-packages" in p for p in sys.path),
                "product_importable": _importable("agentic_os")}

    def _control_handler(self):
        observer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 30

            def log_message(self, *args):
                pass

            def _reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def _authorised(self):
                self.close_connection = True
                if self.headers.get("X-W0-Control") != observer.token:
                    self._reply(403, {"detail": "no control token"})
                    return False
                return True

            def do_GET(self):
                if self._authorised():
                    self._reply(200, observer.state())

            def do_POST(self):
                if not self._authorised():
                    return
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                path, provider = urlsplit(self.path).path, observer.provider
                if path == "/rules":
                    rules = [{"capability": r.get("capability", "*"), "mode": r["mode"], "count": int(r.get("count", -1)),
                              "delay_s": float(r.get("delay_s", 0.0))} for r in body.get("rules", [])]
                    lookup = body.get("lookup", "answer")
                    if any(r["mode"] not in MODES for r in rules) or lookup not in LOOKUP_MODES:
                        self._reply(400, {"detail": "unknown mode"})
                        return
                    with provider.lock:
                        provider.rules, provider.lookup_mode = rules, lookup
                    provider.release.clear()
                elif path == "/release":
                    provider.release.set()
                elif path == "/gone":
                    observer.gone()
                elif path == "/back":
                    observer.back()
                else:
                    self._reply(404, {"detail": "unknown path"})
                    return
                observer.journal.append(event="control", action=path.strip("/"), body=body)
                self._reply(200, {"ok": True})

        return Handler


def _importable(name):
    import importlib.util  # noqa: PLC0415
    return importlib.util.find_spec(name) is not None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--journal", required=True)
    ap.add_argument("--ready", required=True)
    a = ap.parse_args(argv)
    token = os.environ.pop("W0_CONTROL_TOKEN", "")
    if not token:
        print("observer: W0_CONTROL_TOKEN is required", file=sys.stderr)
        return 2
    observer = Observer(a.journal, token)
    tmp = a.ready + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"pid": os.getpid(), "provider_port": observer.provider_port, "control_port": observer.control_port}, fh)
    os.replace(tmp, a.ready)
    parent = os.getppid()

    def watch_parent():                    # never outlive the harness that started it
        while os.getppid() == parent:
            time.sleep(0.5)
        os._exit(0)

    threading.Thread(target=watch_parent, daemon=True).start()
    observer.control.serve_forever(poll_interval=0.05)
    return 0


if __name__ == "__main__":
    sys.exit(main())
