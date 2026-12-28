"""A model endpoint on loopback that can misbehave in every way a model, or the network to it, can: it lies, it answers in chunks or as an event stream, it is cut off, it
closes, it answers an error with a body, it runs out of tokens, it answers while the application's state changes. Every request is recorded.

``text`` is what the model "says": a string, or a callable (request body -> string) for a model that reads its prompt.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Union

MODES = ("json", "chunked", "sse", "cut", "drop", "status", "length", "empty", "filter")


def completion(text: str, finish: str = "stop") -> bytes:
    return json.dumps({"choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": text}}],
                       "usage": {"prompt_tokens": 50, "completion_tokens": max(1, len(text) // 4)}}).encode("utf-8")


class ModelServer:
    def __init__(self, text: Union[str, Callable[[Dict[str, Any]], str]] = "", mode: str = "json", status: int = 500, hook: Optional[Callable[[], None]] = None):
        self.text, self.mode, self.status, self.hook = text, mode, status, hook
        self.requests: List[Dict[str, Any]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code: int, raw: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self._send(200, json.dumps({"data": [{"id": "stub-model"}]}).encode())

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                try:
                    req = json.loads(body or b"{}")
                except ValueError:
                    req = {}
                outer.requests.append(req)
                if outer.hook is not None:
                    outer.hook()                                     # the application's state changes while the model is answering
                text = outer.text(req) if callable(outer.text) else outer.text
                mode = outer.mode
                if mode == "drop":
                    self.close_connection = True
                    return
                if mode == "status":
                    return self._send(outer.status, json.dumps({"error": {"message": text}}).encode())
                if mode == "empty":
                    return self._send(200, completion(""))
                if mode == "length":
                    return self._send(200, completion(text, "length"))
                if mode == "filter":
                    return self._send(200, completion(text, "content_filter"))
                raw = completion(text)
                if mode == "cut":                                    # the headers promise the whole body; half of it arrives, then the connection ends
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw[: len(raw) // 2])
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if mode == "chunked":                                # one valid body, delivered in small pieces of a chunked transfer
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("transfer-encoding", "chunked")
                    self.end_headers()
                    for i in range(0, len(raw), 7):
                        piece = raw[i:i + 7]
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    return
                if mode == "sse":                                    # an event stream: what a server does when it streams although it was not asked to
                    events = b"".join(b"data: " + json.dumps({"choices": [{"delta": {"content": text[i:i + 5]}}]}).encode() + b"\n\n" for i in range(0, len(text), 5))
                    return self._send(200, events + b"data: [DONE]\n\n", "text/event-stream")
                return self._send(200, raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def calls(self) -> int:
        return len(self.requests)

    def prompt(self, i: int = -1) -> str:
        return "\n".join(str(m.get("content", "")) for m in (self.requests[i].get("messages") or []))

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def select(*ids: str) -> str:
    return json.dumps({"lines": list(ids)})
