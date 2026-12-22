"""One disposable Hydra Code Mode v1 daemon per synthetic desktop exercise.

The trusted runner supplies an isolated process with private pipes. No production
writes, raw project data, tokens, daemon-provided destinations or arbitrary JS.
"""
import json
import os
import secrets
import select
import time
import uuid

from qualification.readonly_gateway import project_count


def _send(stream, frame):
    raw = json.dumps(frame, separators=(",", ":")).encode()
    stream.write(len(raw).to_bytes(4, "big") + raw)
    stream.flush()


def _receive(stream, deadline):
    def exact(n):
        buf = bytearray()
        while len(buf) < n:
            wait = deadline - time.monotonic()
            if wait <= 0 or not select.select([stream], [], [], wait)[0]:
                raise TimeoutError("daemon deadline exceeded")
            block = os.read(stream.fileno(), n - len(buf))
            if not block:
                raise EOFError("daemon disconnected")
            buf.extend(block)
        return buf

    size = int.from_bytes(exact(4), "big")
    if not 0 < size <= 8192:
        raise ValueError("unexpected frame length")
    def strict(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate field")
        return dict(pairs)

    return json.loads(exact(size), object_pairs_hook=strict)


def _validate_call(frame, execution, name="projects_count"):
    if (not isinstance(frame, dict) or set(frame) != {
            "type", "execution_id", "cell_id", "invocation_id", "name", "arguments"}
            or frame["type"] != "call" or frame["execution_id"] != execution
            or frame["cell_id"] != "1" or frame["name"] != name
            or frame["arguments"] != {}):
        raise PermissionError("unexpected callback")
    invocation = frame["invocation_id"]
    if not isinstance(invocation, str) or str(uuid.UUID(invocation, version=4)) != invocation:
        raise PermissionError("invalid callback identifier")
    return invocation


def exercise(proc, port, token, *, cancel=False):
    """Use a fresh daemon. A failed or late reply never causes an automatic retry."""
    return _exercise(proc, "projects_count",
                     lambda: project_count(port, token, transport="mcp"),
                     lambda: project_count(port, token, transport="rest"), cancel)


def _exercise(proc, name, invoke, verify, cancel=False):
    if name not in ("projects_count", "commit_fixture"):
        raise ValueError("unknown qualification operation")
    deadline = time.monotonic() + 15
    execution = secrets.token_hex(24)

    def receive():
        return _receive(proc.stdout, deadline)

    try:
        _send(proc.stdin, {"type": "open", "version": 1, "tools": [{
            "name": name, "description": "Synthetic qualification operation",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}}]})
        hello = receive()
        if hello != {"type": "ready", "version": 1} or type(hello["version"]) is not int:
            raise ValueError("protocol mismatch")
        _send(proc.stdin, {"type": "execute", "id": 1, "execution_id": execution,
                           "source": f"text(await tools.{name}({{}}));", "yield_ms": 15000})
        invocation = _validate_call(receive(), execution, name)
        if cancel:
            return None
        if time.monotonic() >= deadline or proc.poll() is not None:
            raise TimeoutError("callback expired before dispatch")
        observed = invoke()
        if type(observed) is not int or observed < 0:
            raise ValueError("invalid observation")
        if time.monotonic() >= deadline or proc.poll() is not None:
            raise TimeoutError("callback expired")
        _send(proc.stdin, {"type": "resolve", "invocation_id": invocation, "result": {"Ok": observed}})
        if receive() != {"type": "closed", "execution_id": execution, "cell_id": "1"}:
            raise ValueError("unexpected cell closure")
        outcome = receive()
        expected = {"cell_id": "1", "content": [{"type": "text", "text": str(observed)}],
                    "status": "completed", "error": None}
        if outcome != {"type": "outcome", "id": 1, "result": {"Ok": expected}} or type(outcome["id"]) is not int:
            raise ValueError("unverified outcome")
        if verify() != observed:
            raise ValueError("observation changed")
        if time.monotonic() >= deadline:
            raise TimeoutError("verification expired")
        return observed
    finally:
        try:
            proc.stdin.close()
            if proc.wait(timeout=5) != 0:
                raise RuntimeError("abnormal worker exit")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            proc.stdout.close()
