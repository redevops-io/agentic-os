#!/usr/bin/env python3
"""A real OpenAI-compatible model endpoint on loopback for the integrated journey, and a recording front for it (standard library only).

Three ways to get the model, in the order the journey prefers them:

  mlx      ``mlx_lm.server`` serving a small model already on disk (macOS, Apple silicon): ``--model-path DIR``
  llama    ``llama-server`` (llama.cpp) serving a small GGUF already on disk (any OS): ``--model-path FILE.gguf``
  builtin  the minimal OpenAI-compatible server below: deterministic text, real HTTP, real token counts. It is a real server process the
           app talks to, NOT a language model; a journey run on it says so in its result (``model_server.kind == "builtin"``) and can
           never qualify.
  url      a server someone else started on this machine's loopback. It is refused if it says it is the builtin server; like mlx and
           llama it counts as a language model only once it answered ``check_language_model``'s question right.

Whatever answers, the app is pointed at the RECORDING FRONT (``RecordingFront``), a loopback proxy that forwards every request unchanged
to the server, rewrites only the model alias to the server's own model id, and appends one line per call to ``calls.jsonl``: when, which
path, the alias and the served model, prompt/completion tokens, finish reason, HTTP status, milliseconds. The prompt and the answer are
kept only as their length and sha256: the journey proves THAT the model answered the app, not what it said.

    python3 model_server.py --kind mlx --model-path ~/.cache/.../snapshots/<rev> --alias qwen2.5-0.5b-instruct --out DIR
    python3 model_server.py --kind builtin --out DIR

prints one JSON line ``{"url": "http://127.0.0.1:<front>/v1", "alias": ..., "kind": ..., "served_model": ..., "pid": ...}`` and serves
until stdin closes or SIGTERM. Only loopback addresses are ever bound or forwarded to.
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from cores import local_opener

LOOPBACK = "127.0.0.1"


def _loopback_origin(value: str) -> bool:
    found = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/?", value)
    return bool(found and 0 < int(found[1]) <= 65535)


def free_port() -> int:
    s = socket.socket()
    s.bind((LOOPBACK, 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ── the builtin minimal server ──────────────────────────────────────────────────────────────────────────────────────────────────────

def _words(text: str) -> List[str]:
    return [w for w in text.replace("\n", " ").split(" ") if w]


def builtin_reply(messages: List[Dict[str, Any]]) -> str:
    """A deterministic, short, plain answer built from the last user message. It never claims to be a model's judgement."""
    last = ""
    for m in messages or []:
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            last = c if isinstance(c, str) else " ".join(str(p.get("text", "")) for p in c or [] if isinstance(p, dict))
    head = " ".join(_words(last)[:12])
    return f"Noted: {head}" if head else "Noted."


class _Threaded(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_builtin_handler(model_id: str):
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # noqa: D401 - quiet
            pass

        def _json(self, code: int, doc: Dict[str, Any]) -> None:
            raw = json.dumps(doc).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            if self.path.rstrip("/") in ("/v1/models", "/models"):
                return self._json(200, {"object": "list", "data": [{"id": model_id, "object": "model", "owned_by": "builtin"}]})
            if self.path.rstrip("/") in ("", "/health", "/v1"):
                return self._json(200, {"ok": True})
            return self._json(404, {"error": {"message": "not found"}})

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("content-length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._json(400, {"error": {"message": "bad json"}})
            if self.path.rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
                return self._json(404, {"error": {"message": "not found"}})
            msgs = body.get("messages") or []
            text = builtin_reply(msgs)
            prompt_tokens = sum(len(_words(str(m.get("content", "")))) for m in msgs if isinstance(m, dict)) or 1
            completion_tokens = len(_words(text)) or 1
            if body.get("stream"):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("connection", "close")
                self.end_headers()
                for i, w in enumerate(_words(text)):
                    chunk = {"id": "cmpl-builtin", "object": "chat.completion.chunk", "model": model_id,
                             "choices": [{"index": 0, "delta": {"content": (" " if i else "") + w}, "finish_reason": None}]}
                    self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                end = {"id": "cmpl-builtin", "object": "chat.completion.chunk", "model": model_id, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "total_tokens": prompt_tokens + completion_tokens}}
                self.wfile.write(b"data: " + json.dumps(end).encode() + b"\n\ndata: [DONE]\n\n")
                self.close_connection = True
                return None
            return self._json(200, {"id": "cmpl-builtin", "object": "chat.completion", "created": int(time.time()), "model": model_id,
                                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
                                    "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "total_tokens": prompt_tokens + completion_tokens}})
    return H


# ── the recording front ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

class RecordingFront:
    """Loopback proxy: forwards to ``upstream`` (loopback only), maps ``alias`` -> ``served_model``, records one line per call."""

    def __init__(self, upstream: str, alias: str, served_model: str, calls: Path, port: int = 0):
        if not _loopback_origin(upstream):
            raise ValueError("the model server must be on loopback")
        self.upstream, self.alias, self.served_model, self.calls = upstream.rstrip("/"), alias, served_model, calls
        self.lock = threading.Lock()
        self.aliases = (alias,)
        front = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _relay(self, method: str) -> None:
                t0 = time.time()
                n = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(n) if n else b""
                body: Any = None
                if raw:
                    try:
                        body = json.loads(raw)
                    except ValueError:
                        body = None
                asked = body.get("model") if isinstance(body, dict) else None
                if isinstance(body, dict) and (asked in (*front.aliases, None, "") or asked == front.served_model):
                    body["model"] = front.served_model
                    raw = json.dumps(body).encode()
                path = self.path if self.path.startswith("/v1") else "/v1" + self.path
                headers = {"content-type": self.headers.get("content-type", "application/json")}
                if self.headers.get("authorization"):
                    headers["authorization"] = self.headers["authorization"]
                req = urllib.request.Request(front.upstream + path, data=raw if method == "POST" else None, method=method, headers=headers)
                status, out, ctype = 502, b"", "application/json"
                try:
                    with local_opener().open(req, timeout=600) as r:
                        status, out, ctype = r.status, r.read(), r.headers.get("content-type", "application/json")
                except urllib.error.HTTPError as e:
                    status, out = e.code, e.read() or b""
                except (urllib.error.URLError, OSError) as e:
                    out = json.dumps({"error": {"message": f"model server unreachable: {type(e).__name__}"}}).encode()
                if method == "GET" and path.rstrip("/") == "/v1/models" and status == 200:
                    # present only the aliases under test, and nothing else of the server's catalogue (a cache may list unrelated models)
                    out = json.dumps({"object": "list", "data": [{"id": name, "object": "model", "owned_by": "local"} for name in front.aliases]}).encode()
                    ctype = "application/json"
                rec: Dict[str, Any] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), "method": method, "path": path, "status": status,
                                       "ms": int((time.time() - t0) * 1000), "asked_model": asked, "served_model": Path(str(front.served_model)).name,
                                       "request_sha256": _sha(raw) if raw else None, "request_bytes": len(raw), "response_sha256": _sha(out), "response_bytes": len(out),
                                       "stream": bool(isinstance(body, dict) and body.get("stream")),
                                       # which key came with the call: a 12-hex prefix of the header's sha256, never the key
                                       "auth_sha256_12": _sha(self.headers["authorization"].encode())[:12] if self.headers.get("authorization") else None}
                if path.rstrip("/").endswith("/chat/completions") or path.rstrip("/").endswith("/completions"):
                    rec.update(completion_facts(out, ctype))
                with front.lock:
                    with front.calls.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec) + "\n")
                self.send_response(status)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):  # noqa: N802
                self._relay("GET")

            def do_POST(self):  # noqa: N802
                self._relay("POST")

        self.httpd = _Threaded((LOOPBACK, port), H)
        self.port = self.httpd.server_address[1]
        self.url = f"http://{LOOPBACK}:{self.port}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()


def completion_facts(out: bytes, ctype: str) -> Dict[str, Any]:
    """Tokens, finish reason and whether text came back, from a JSON reply or an SSE stream."""
    facts: Dict[str, Any] = {"completion": True, "prompt_tokens": None, "completion_tokens": None, "finish_reason": None, "text_chars": 0}
    docs: List[Dict[str, Any]] = []
    if "event-stream" in (ctype or ""):
        for line in out.decode("utf-8", "replace").splitlines():
            if line.startswith("data: ") and line[6:].strip() not in ("", "[DONE]"):
                try:
                    docs.append(json.loads(line[6:]))
                except ValueError:
                    pass
    else:
        try:
            docs.append(json.loads(out))
        except ValueError:
            return facts
    for d in docs:
        if not isinstance(d, dict):
            continue
        u = d.get("usage") or {}
        if u.get("prompt_tokens") is not None:
            facts["prompt_tokens"] = u.get("prompt_tokens")
        if u.get("completion_tokens") is not None:
            facts["completion_tokens"] = u.get("completion_tokens")
        if d.get("model"):
            facts["reply_model"] = Path(str(d["model"])).name
        for ch in d.get("choices") or []:
            msg = ch.get("message") or ch.get("delta") or {}
            facts["text_chars"] += len(msg.get("content") or "") + len(ch.get("text") or "")
            if ch.get("finish_reason"):
                facts["finish_reason"] = ch["finish_reason"]
    return facts


def read_calls(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def answered(calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The calls a model really answered: a completion with HTTP 200, completion tokens and text."""
    return [c for c in calls if c.get("completion") and c.get("status") == 200 and (c.get("completion_tokens") or 0) > 0 and c.get("text_chars", 0) > 0]


# ── starting a server ───────────────────────────────────────────────────────────────────────────────────────────────────────────────

def wait_http(url: str, seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with local_opener().open(url, timeout=3) as r:
                if r.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(1)
    return False


def start_backend(kind: str, model_path: str, out: Path, alias: str) -> Dict[str, Any]:
    """Start the server process (or thread). Returns {kind, url, served_model, proc|httpd}.

    ``url``: a model server someone else started, reachable on THIS machine's loopback (for example the host's mlx server forwarded
    into a VM over ssh): ``model_path`` is its address. Nothing is started; the front records the calls all the same."""
    if kind == "url":
        up = model_path.rstrip("/")
        if up.endswith("/v1"):
            up = up[:-3]
        if not _loopback_origin(up):
            raise ValueError("--model-path for kind url must be a loopback address")
        if not wait_http(up + "/v1/models", 60):
            raise RuntimeError(f"nothing answers /v1/models at {up}")
        with local_opener().open(up + "/v1/models", timeout=10) as r:
            listed = [m for m in (json.loads(r.read()).get("data") or []) if isinstance(m, dict)]
        if any(str(m.get("owned_by", "")).lower() == "builtin" for m in listed):
            raise RuntimeError(f"the server at {up} is this harness's builtin server (owned_by builtin), not a language model")
        ids = [m.get("id") for m in listed]
        # whether it is a language model is not assumed: ModelEndpoint.check_language_model() asks it a question with one right answer
        return {"kind": kind, "upstream": up, "served_model": ids[0] if ids else alias, "is_language_model": None}
    port = free_port()
    if kind == "builtin":
        httpd = _Threaded((LOOPBACK, port), make_builtin_handler(alias))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return {"kind": kind, "upstream": f"http://{LOOPBACK}:{port}", "served_model": alias, "httpd": httpd, "is_language_model": False}
    if kind == "mlx":
        exe = shutil.which("mlx_lm.server") or str(Path.home() / ".local" / "bin" / "mlx_lm.server")
        argv = [exe, "--model", model_path, "--host", LOOPBACK, "--port", str(port)]
        served = model_path
    elif kind == "llama":
        exe = shutil.which("llama-server") or "llama-server"
        argv = [exe, "-m", model_path, "--host", LOOPBACK, "--port", str(port), "-c", "8192", "--alias", alias]
        served = alias
    else:
        raise ValueError(f"unknown model server kind {kind!r}")
    if not Path(exe).exists() and not shutil.which(exe):
        raise FileNotFoundError(f"{kind}: {exe} not found")
    if not Path(model_path).exists():
        raise FileNotFoundError(f"{kind}: no model at the given path")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", str(out)), "LANG": "C.UTF-8",
           "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    log = (out / f"{kind}-server.log").open("wb")
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
    if not wait_http(f"http://{LOOPBACK}:{port}/v1/models", 240):
        proc.terminate()
        raise RuntimeError(f"{kind} server did not answer /v1/models within 240 s (log: {out / (kind + '-server.log')})")
    return {"kind": kind, "upstream": f"http://{LOOPBACK}:{port}", "served_model": served, "proc": proc, "is_language_model": None}


class ModelEndpoint:
    """The server and its recording front, started together and stopped together."""

    def __init__(self, kind: str, model_path: str, out: Path, alias: str):
        out.mkdir(parents=True, exist_ok=True)
        self.out, self.alias = out, alias
        self.backend = start_backend(kind, model_path, out, alias)
        self.calls = out / "calls.jsonl"
        self.front = RecordingFront(self.backend["upstream"], alias, self.backend["served_model"], self.calls)
        self.url = self.front.url

    #: a question with one right answer: a language model names it; an echo, a canned reply or the builtin server does not
    LANGUAGE_QUESTION = "What is the capital city of France? Answer with one word."
    LANGUAGE_ANSWER = "paris"

    def check_language_model(self) -> Dict[str, Any]:
        """Ask the server, through the recording front, a question only a language model answers right. Sets ``is_language_model``
        to whether it did; the answer's words are not kept, only whether the right one is in it. The builtin server is never one."""
        out: Dict[str, Any] = {"asked": "one factual question through the recording front", "status": None, "right_answer": False}
        if self.backend["kind"] == "builtin":
            self.backend["is_language_model"] = False
            return {**out, "skipped": "the builtin server is not a language model"}
        body = json.dumps({"model": self.alias, "messages": [{"role": "user", "content": self.LANGUAGE_QUESTION}], "max_tokens": 24,
                           "temperature": 0, "stream": False}).encode()
        req = urllib.request.Request(self.url + "/chat/completions", data=body, method="POST", headers={"content-type": "application/json"})
        text = ""
        try:
            with local_opener().open(req, timeout=300) as r:
                out["status"] = r.status
                doc = json.loads(r.read() or b"{}")
            ch = (doc.get("choices") or [{}])[0] if isinstance(doc, dict) else {}
            text = str((ch.get("message") or {}).get("content") or ch.get("text") or "")
        except (urllib.error.URLError, OSError, ValueError) as e:
            out["error"] = type(e).__name__
        words = text.strip().lower()
        out["answer_chars"] = len(text)
        out["right_answer"] = bool(out["status"] == 200 and self.LANGUAGE_ANSWER in words and not words.startswith("noted:")
                                   and self.LANGUAGE_QUESTION.lower()[:30] not in words)
        self.backend["is_language_model"] = out["right_answer"]
        return out

    def describe(self) -> Dict[str, Any]:
        b = self.backend
        return {"kind": b["kind"], "is_language_model": b["is_language_model"] is True, "url": self.url, "alias": self.alias,
                "served_model_sha256": _sha(str(b["served_model"]).encode()), "served_model_name": Path(str(b["served_model"])).name,
                "pid": b["proc"].pid if b.get("proc") else os.getpid(), "calls_file": str(self.calls)}

    def calls_now(self) -> List[Dict[str, Any]]:
        return read_calls(self.calls)

    def stop(self) -> None:
        try:
            self.front.close()
        finally:
            if self.backend.get("proc"):
                p = self.backend["proc"]
                p.terminate()
                try:
                    p.wait(20)
                except subprocess.TimeoutExpired:
                    p.kill()
            if self.backend.get("httpd"):
                self.backend["httpd"].shutdown()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kind", choices=("mlx", "llama", "builtin", "url"), required=True)
    ap.add_argument("--model-path", default="")
    ap.add_argument("--alias", default="journey-model")
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    ep = ModelEndpoint(a.kind, a.model_path, a.out, a.alias)
    print(json.dumps(ep.describe()), flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    threading.Thread(target=lambda: (sys.stdin.read(), stop.set()), daemon=True).start()
    stop.wait()
    ep.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
