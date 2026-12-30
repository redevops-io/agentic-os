#!/usr/bin/env python3
"""An OpenAI-compatible STAND-IN server for a real-build UI audit. It is not a language model: it lists one model and answers every chat with a fixed
sentence, so the app's model paths (detect, list, authorize, test, ask, refuse a wrong key, report a missing model) can be driven without a real key.

    standin_model.py --port N --log FILE [--host 127.0.0.1] [--model NAME] [--key-file F] [--mode normal|unknown-model|500]

GET  /v1/models            -> {"object": "list", "data": [{"id": NAME}]}
POST /v1/chat/completions  -> a fixed answer that quotes nothing from the prompt
With --key-file, a request whose "Authorization: Bearer <key>" is not that file's content gets 401. Make the key with `make-key FILE` (random,
written mode 0600, never printed). The log (JSON lines) keeps the method, path, status and sha256("Bearer <key>")[:12] of the header, never a key:
compare that fingerprint with `fingerprint FILE` to show the app sent the saved key after a restart. Standard library only.

    standin_model.py make-key FILE        a random dummy key
    standin_model.py fingerprint FILE     sha256("Bearer <key>")[:12], as the log writes it
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import secrets
import sys
import time


def fingerprint(key: str) -> str:
    return hashlib.sha256(("Bearer " + key).encode()).hexdigest()[:12]


def serve(a) -> None:
    key = open(a.key_file, encoding="utf-8").read().strip() if a.key_file else ""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _out(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            auth = self.headers.get("Authorization", "")
            with open(a.log, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "m": self.command, "p": self.path, "code": code,
                                    "auth_fp": hashlib.sha256(auth.encode()).hexdigest()[:12] if auth else None}) + "\n")

        def _authed(self):
            return not key or self.headers.get("Authorization", "") == "Bearer " + key

        def do_GET(self):
            if not self._authed():
                return self._out(401, {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error", "code": "invalid_api_key"}})
            if self.path.split("?")[0].rstrip("/").endswith("/models"):
                return self._out(200, {"object": "list", "data": [{"id": a.model, "object": "model", "owned_by": "stand-in"}]})
            return self._out(404, {"error": {"message": "not found"}})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                body = {}
            if not self._authed():
                return self._out(401, {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error", "code": "invalid_api_key"}})
            if a.mode == "500":
                return self._out(500, {"error": {"message": "internal error"}})
            if not self.path.split("?")[0].rstrip("/").endswith("/chat/completions"):
                return self._out(404, {"error": {"message": "not found"}})
            if a.mode == "unknown-model" or body.get("model") != a.model:
                return self._out(404, {"error": {"message": f"The model `{body.get('model')}` does not exist", "type": "invalid_request_error",
                                                 "code": "model_not_found"}})
            text = "This is the audit stand-in server answering. It is not a language model."
            return self._out(200, {"id": "standin-1", "object": "chat.completion", "created": int(time.time()), "model": a.model,
                                   "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                                   "usage": {"prompt_tokens": 10, "completion_tokens": 14, "total_tokens": 24}})

    http.server.ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["make-key"] and len(argv) == 2:
        fd = os.open(argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("sk-standin-" + secrets.token_urlsafe(24))
        print(f"key written to {argv[1]} (fingerprint {fingerprint(open(argv[1], encoding='utf-8').read().strip())})")
        return 0
    if argv[:1] == ["fingerprint"] and len(argv) == 2:
        print(fingerprint(open(argv[1], encoding="utf-8").read().strip()))
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--model", default="audit-standin-1")
    ap.add_argument("--key-file", default="")
    ap.add_argument("--mode", default="normal", choices=("normal", "unknown-model", "500"))
    ap.add_argument("--log", required=True)
    serve(ap.parse_args(argv))
    return 0


if __name__ == "__main__":
    sys.exit(main())
