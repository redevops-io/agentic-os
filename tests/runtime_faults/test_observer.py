"""The observer is independent of the runtime process: stdlib only, its own journal, no import of the product. And its reply modes do what they say."""
from __future__ import annotations

import ast
import http.client
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from tests.runtime_faults import judge
from tests.runtime_faults.driver import OBSERVER, ObserverProcess

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the fault harness is POSIX only")
_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


@pytest.fixture
def observer(tmp_path):
    process = ObserverProcess(tmp_path / "observer")
    yield process
    process.close()


def invoke(observer, key="k1", capability="op.a", timeout=10):
    body = json.dumps({"capability": capability, "inputs": {"_mission": "m"}, "idempotency_key": key}).encode()
    request = urllib.request.Request(observer.url + "/invoke", data=body, headers={"Content-Type": "application/json"})
    with _OPEN(request, timeout=timeout) as response:
        return json.loads(response.read())


def lookup(observer, key):
    with _OPEN(f"{observer.url}/lookup?key={key}", timeout=10) as response:
        return json.loads(response.read())


def journal(observer, event="received"):
    return [r for r in judge.read_journal(observer.journal) if r["event"] == event]


def test_the_observer_imports_only_the_standard_library():
    tree = ast.parse(OBSERVER.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import would tie the observer to the harness package"
            names.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("__import__", "exec", "eval")
    assert names and names <= set(sys.stdlib_module_names), names - set(sys.stdlib_module_names)
    assert "agentic_os" not in names and "tests" not in names


def test_the_running_observer_cannot_import_the_product_and_has_loaded_nothing_but_the_standard_library(observer):
    state = observer.control("/state")
    assert state["pid"] != os.getpid()
    assert state["non_stdlib_modules"] == [] and state["product_importable"] is False and state["site_packages_on_path"] is False


def test_the_control_port_needs_the_token(observer):
    with pytest.raises(urllib.error.HTTPError) as refused:
        _OPEN(observer.control_url + "/state", timeout=10)
    assert refused.value.code == 403


def test_a_journal_that_was_edited_or_cut_in_the_middle_does_not_verify(observer):
    for key in ("a", "b", "c"):
        invoke(observer, key)
    observer.close()
    assert [r["key"] for r in journal(observer)] == ["a", "b", "c"]
    lines = observer.journal.read_bytes().splitlines(keepends=True)
    for damaged in (b"".join(lines).replace(b'"key":"b"', b'"key":"x"'), b"".join(lines[:2] + lines[3:])):
        observer.journal.write_bytes(damaged)
        with pytest.raises(judge.RawEvidenceError):
            judge.read_journal(observer.journal)


def test_an_existing_journal_is_never_reused(tmp_path):
    from tests.runtime_faults import observer as module
    (tmp_path / "journal.jsonl").write_text("")
    with pytest.raises(FileExistsError):
        module.Journal(str(tmp_path / "journal.jsonl"))


def test_every_request_is_counted_and_a_repeated_key_is_a_second_effect(observer):
    invoke(observer, "same")
    invoke(observer, "same")
    assert [(r["key"], r["applied"]) for r in journal(observer)] == [("same", True), ("same", True)]
    assert lookup(observer, "same")["count"] == 2 and lookup(observer, "other")["found"] is False


@pytest.mark.parametrize("mode, applied, fails", [
    ("drop_reply", True, True), ("error_after_apply", True, True), ("error_before_apply", False, True),
    ("duplicate_reply", True, False), ("normal", True, False)])
def test_reply_modes(observer, mode, applied, fails):
    observer.control("/rules", {"rules": [{"capability": "op.a", "mode": mode, "count": 1}]})
    if fails:
        with pytest.raises((OSError, http.client.HTTPException)):
            invoke(observer)
    else:
        assert invoke(observer)["result"]["status"] == "ok"
    (record,) = journal(observer)
    assert record["mode"] == mode and record["applied"] is applied and lookup(observer, "k1")["found"] is applied
    assert invoke(observer, "k2")["result"]["status"] == "ok"                       # count 1: the next request is normal


def test_a_duplicate_reply_is_two_replies_on_the_wire(observer):
    observer.control("/rules", {"rules": [{"mode": "duplicate_reply", "count": 1}]})
    host, port = observer.url[len("http://"):].split(":")
    body = json.dumps({"capability": "op.a", "idempotency_key": "k"}).encode()
    with socket.create_connection((host, int(port)), timeout=10) as connection:
        connection.sendall(b"POST /invoke HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        received = b""
        while chunk := connection.recv(4096):
            received += chunk
    assert received.count(b"HTTP/1.1 200") == 2


def test_a_delayed_reply_arrives_after_the_callers_timeout_and_the_effect_is_still_counted(observer):
    observer.control("/rules", {"rules": [{"mode": "delay", "count": 1, "delay_s": 1.0}]})
    with pytest.raises((TimeoutError, urllib.error.URLError)):
        invoke(observer, timeout=0.3)
    assert len(journal(observer)) == 1 and lookup(observer, "k1")["found"] is True


def test_replies_can_come_back_out_of_order(observer):
    observer.control("/rules", {"rules": [{"capability": "op.first", "mode": "reorder", "count": 1}]})
    done: list = []
    first = threading.Thread(target=lambda: (invoke(observer, "1", "op.first"), done.append("first")))
    first.start()
    deadline = time.monotonic() + 10
    while not observer.received("op.first") and time.monotonic() < deadline:
        time.sleep(0.01)
    invoke(observer, "2", "op.second")
    first.join(20)
    replies = [r["request"] for r in journal(observer, "replied")]
    requests = {r["capability"]: r["n"] for r in journal(observer)}
    assert replies == [requests["op.second"], requests["op.first"]] and done == ["first"]


def test_a_provider_that_has_gone_away_refuses_the_connection_and_comes_back(observer):
    observer.control("/gone", {})
    with pytest.raises(urllib.error.URLError):
        invoke(observer)
    observer.control("/back", {})
    assert invoke(observer)["result"]["status"] == "ok"
    assert len(journal(observer)) == 1


def test_an_inconclusive_or_failing_lookup_says_so(observer):
    invoke(observer)
    observer.control("/rules", {"rules": [], "lookup": "inconclusive"})
    assert lookup(observer, "k1") == {"found": None}
    observer.control("/rules", {"rules": [], "lookup": "error"})
    with pytest.raises(urllib.error.HTTPError):
        lookup(observer, "k1")


def test_the_runtime_process_is_given_neither_the_journal_nor_the_control_token_nor_any_secret(tmp_path, monkeypatch):
    from tests.runtime_faults import backends
    monkeypatch.setenv("AGENTIC_OS_APPROVAL_SECRET", "x" * 40)
    monkeypatch.setenv("W0_CONTROL_TOKEN", "t")
    monkeypatch.setenv("SOME_API_KEY", "k")
    env = backends.get("native").environment(tmp_path)
    assert not {"AGENTIC_OS_APPROVAL_SECRET", "APPROVAL_SECRET", "W0_CONTROL_TOKEN", "SOME_API_KEY"} & set(env)
    assert not any("observer" in str(v) for v in env.values())
    child = (Path(OBSERVER).parent / "backends" / "native_child.py").read_text(encoding="utf-8")
    assert "journal" not in child.split('"""', 2)[2] and "control_url" not in child
