"""No external executable required. Emulate only the daemon's framed pipe."""
import io
import os
import uuid

import pytest

from qualification.clients import hydra_gateway as hg


def call():
    return dict(type="call", execution_id="current", cell_id="1", invocation_id=str(uuid.uuid4()),
                name="projects_count", arguments={})


@pytest.mark.parametrize("bad", [
    {"execution_id": "stale"}, {"name": "projects.delete"}, {"arguments": {"token": "forged"}},
    {"cell_id": "2"}, {"invocation_id": "1"}, {"type": "outcome"}, {"tenant": "other"},
])
def test_forged_callback(bad):
    with pytest.raises((ValueError, PermissionError)):
        hg._validate_call({**call(), **bad}, "current")


class Worker:
    def __init__(self, events):
        read, write = os.pipe()
        self.stdout = os.fdopen(read, "rb")
        self.stdin = io.BytesIO()
        self.reaped = False
        with os.fdopen(write, "wb") as out:
            hg._send(out, {"type": "ready", "version": 1})
            for event in events:
                hg._send(out, event)

    def wait(self, timeout):
        self.reaped = True
        return 0

    def poll(self):
        return 0 if self.reaped else None


@pytest.mark.parametrize("mode", ["complete", "cancel", "disconnect", "duplicate", "stale", "different", "revoke"])
def test_disposable_read(monkeypatch, mode):
    monkeypatch.setattr(hg.secrets, "token_hex", lambda n: "current")
    reads = []

    def observe(port, token, *, transport):
        reads.append(transport)
        if mode == "revoke" and transport == "rest":
            raise PermissionError()
        return 3

    monkeypatch.setattr(hg, "project_count", observe)
    event = call()
    close = dict(type="closed", cell_id="1", execution_id="old" if mode == "stale" else "current")
    output = dict(cell_id="1", status="completed", error=None,
                  content=[dict(type="text", text="4" if mode == "different" else "3")])
    events = [event, close, dict(type="outcome", id=1, result={"Ok": output})]
    if mode == "disconnect":
        events = [event]
    if mode == "duplicate":
        events.insert(1, event)
    worker = Worker(events)
    if mode == "complete":
        assert hg.exercise(worker, 1, "fixture") == 3
        assert reads == ["mcp", "rest"]
    elif mode == "cancel":
        assert hg.exercise(worker, 1, "fixture", cancel=True) is None and not reads
    else:
        with pytest.raises((PermissionError, EOFError, ValueError)):
            hg.exercise(worker, 1, "fixture")
        assert reads.count("mcp") == 1
    assert worker.reaped and worker.stdin.closed and worker.stdout.closed
