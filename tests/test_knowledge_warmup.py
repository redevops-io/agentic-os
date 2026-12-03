"""F-2: the first "Your context" request after a start took ~16.5 s on Windows because it was the first import of the knowledge package, pypdf and cryptography.

The fix computes the static part of ``capabilities.report()`` once (and in a thread at service start), and joins that thread, with a cap, before the
service says it is ready. These tests pin what must NOT change: the report is only ever what a real import and a real probe measured (never a default
while the import is pending), a failed PDF import still says ``pdf: false``, the live part (``extraction``) is read at every call, and a slow warm-up
cannot hold the service past its cap.
"""
from __future__ import annotations

import threading
import time

import pytest

from agentic_os import local_serve
from agentic_os.knowledge import capabilities as caps


@pytest.fixture(autouse=True)
def _fresh_memo(monkeypatch):
    monkeypatch.setattr(caps, "_static_memo", None)


def _stub_pypdf(monkeypatch, results, gate=None, calls=None):
    """Replace the real pypdf import: ``results`` is consumed one call at a time (the last one repeats); ``gate`` (an Event) holds the import pending."""
    seq = list(results)

    def fake():
        if calls is not None:
            calls.append(time.perf_counter())
        if gate is not None:
            assert gate.wait(30), "the test never released the import"
        return seq.pop(0) if len(seq) > 1 else seq[0]
    monkeypatch.setattr(caps, "_import_pypdf", fake)


def test_the_report_is_what_the_real_import_and_probe_say():
    # the same two facts the old report() computed inline, taken independently here
    from agentic_os.knowledge.fts_store import fts5_available
    try:
        import pypdf
        want_pdf, want_version = True, getattr(pypdf, "__version__", "")
    except Exception:  # noqa: BLE001
        want_pdf, want_version = False, ""
    r = caps.report()
    assert r["engine"] == ("fts5" if fts5_available() else "python-bm25")
    assert (r["pdf"], r["pypdf"]) == (want_pdf, want_version)
    assert r["docx"] is True and r["isolated"] == "child-process"
    assert set(r) == {"engine", "pdf", "pypdf", "docx", "isolated", "extraction"}


def test_the_static_part_is_measured_once_and_the_live_part_at_every_call(monkeypatch):
    calls = []
    _stub_pypdf(monkeypatch, [(True, "9.9.9")], calls=calls)
    n = {"i": 0}

    def diag(**_kw):
        n["i"] += 1
        return {"seen": n["i"]}
    monkeypatch.setattr("agentic_os.knowledge.extraction_guard.diagnostics", diag)
    a, b = caps.report(), caps.report()
    assert len(calls) == 1                                    # the import ran once
    assert (a["pdf"], a["pypdf"]) == (True, "9.9.9") == (b["pdf"], b["pypdf"])
    assert a["extraction"] == {"seen": 1} and b["extraction"] == {"seen": 2}   # never cached


def test_a_failed_pdf_import_still_says_pdf_false_and_is_tried_again(monkeypatch):
    calls = []
    _stub_pypdf(monkeypatch, [(False, ""), (True, "7.2.0")], calls=calls)
    first = caps.report()
    assert (first["pdf"], first["pypdf"]) == (False, "")      # said honestly, as before
    assert caps._static_memo is None                          # a failure is not remembered as a fact
    second = caps.report()
    assert (second["pdf"], second["pypdf"]) == (True, "7.2.0") and len(calls) == 2


def test_a_report_made_while_the_import_is_pending_waits_for_the_real_answer_not_a_default(monkeypatch):
    gate = threading.Event()
    _stub_pypdf(monkeypatch, [(True, "1.2.3")], gate=gate)
    out = []
    t = threading.Thread(target=lambda: out.append(caps.report()), daemon=True)
    t.start()
    t.join(0.4)
    assert t.is_alive() and out == []                         # nothing was answered from a constant while the import is pending
    assert caps._static_memo is None
    second = []
    t2 = threading.Thread(target=lambda: second.append(caps.report()), daemon=True)
    t2.start()
    t2.join(0.2)
    assert t2.is_alive() and second == []                     # a second caller waits for the same work, it does not guess
    gate.set()
    t.join(10); t2.join(10)
    assert out[0]["pdf"] is True and out[0]["pypdf"] == "1.2.3" and (second[0]["pdf"], second[0]["pypdf"]) == (True, "1.2.3")


def test_the_warmup_fills_the_memo_so_the_first_request_does_not_import(monkeypatch):
    calls = []
    _stub_pypdf(monkeypatch, [(True, "4.5.6")], calls=calls)
    w = caps.start_warm()
    assert w.wait(20) is True and w.error == "" and w.seconds is not None
    assert caps._static_memo is not None and caps._static_memo[1:] == (True, "4.5.6")
    n = len(calls)
    assert caps.report()["pypdf"] == "4.5.6" and len(calls) == n   # the request found it done


def test_the_warmup_has_a_cap_and_keeps_loading_after_it(monkeypatch):
    gate = threading.Event()
    _stub_pypdf(monkeypatch, [(True, "1.0")], gate=gate)
    w = caps.start_warm()
    t0 = time.perf_counter()
    assert w.wait(0.3) is False and time.perf_counter() - t0 < 5     # the cap returns control; nothing raised
    assert not w.done and caps._static_memo is None                  # still loading: nothing is claimed
    gate.set()
    assert w.wait(20) is True and caps._static_memo is not None      # it was never abandoned


def test_a_failing_warmup_is_logged_not_hidden_and_the_request_sees_the_same_error(monkeypatch, capsys):
    def boom():
        raise RuntimeError("fts store broke")
    monkeypatch.setattr("agentic_os.knowledge.fts_store.fts5_available", boom)
    w = caps.start_warm()
    assert w.wait(20) is True                                        # finished, did not raise out of the thread
    assert "RuntimeError" in w.error
    assert "warm-up failed" in capsys.readouterr().err
    with pytest.raises(RuntimeError, match="fts store broke"):       # the route repeats the work and fails as it did before
        caps.report()


# ── local_serve: where the warm-up starts and where it is joined ─────────────────────────────────────────────


class _FakeWarmer:
    def __init__(self, events, finishes=True):
        self.events, self.finishes, self.caps = events, finishes, []

    def wait(self, cap_s):
        self.caps.append(cap_s)
        self.events.append("wait")
        return self.finishes


def _serve_with_stubs(monkeypatch, *, finishes, handoff=False):
    import uvicorn
    from agentic_os import projects_api
    events, errs = [], []
    warmer = _FakeWarmer(events, finishes)
    monkeypatch.setattr(local_serve, "_start_warm", lambda: (events.append("start_warm"), warmer)[1])
    monkeypatch.setattr(projects_api, "mounted_app", lambda *a, **k: (events.append("mounted_app"), object())[1])
    monkeypatch.setattr(local_serve, "_err", lambda m: (errs.append(m), events.append("link" if "#lc=" in m else "err"))[0])
    if handoff:
        monkeypatch.setattr(local_serve, "_handoff_writer", lambda spec: ((lambda line: events.append("handoff")), (lambda: None)))

    class _Server:
        def __init__(self, config):
            pass

        def run(self, sockets=None):
            events.append("run")
            for s in sockets or []:
                s.close()
    monkeypatch.setattr(uvicorn, "Server", _Server)
    for k in ("AGENTIC_OS_BIND_HOST", "AGENTIC_OS_BEHIND_PROXY"):
        monkeypatch.delenv(k, raising=False)
    env = {"PROJECTS_PORT": "0", "PROJECTS_HOST": "127.0.0.1"}
    if handoff:
        env["AGENTIC_OS_HANDOFF"] = "stdout"
    local_serve.serve(env)
    return events, errs, warmer


def test_the_warmup_starts_before_the_app_is_built_and_is_joined_before_the_sign_in_link(monkeypatch):
    events, errs, warmer = _serve_with_stubs(monkeypatch, finishes=True)
    assert events.index("start_warm") < events.index("mounted_app") < events.index("wait") < events.index("link") < events.index("run")
    assert warmer.caps == [20.0] and local_serve.WARM_CAP_S == 20.0
    assert not any("still running" in e for e in errs)


def test_the_warmup_is_joined_before_the_launcher_hand_off_line(monkeypatch):
    events, _errs, _w = _serve_with_stubs(monkeypatch, finishes=True, handoff=True)
    assert events.index("start_warm") < events.index("mounted_app") < events.index("wait") < events.index("handoff") < events.index("run")
    assert "link" not in events                                      # launcher mode prints no link


def test_past_the_cap_the_service_still_starts_and_says_so(monkeypatch):
    events, errs, _w = _serve_with_stubs(monkeypatch, finishes=False)
    assert events.index("wait") < events.index("link") < events.index("run")      # it serves anyway
    assert any("knowledge warm-up still running after 20 s" in e for e in errs)


def test_the_cap_leaves_a_margin_inside_the_launcher_ready_timeout():
    import re
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "deploy/launcher/src-tauri/src/launch.rs").read_text(encoding="utf-8")
    ready = int(re.search(r"READY_TIMEOUT[^=]*=\s*Duration::from_secs\((\d+)\)", src).group(1))
    assert ready == 90 and local_serve.WARM_CAP_S <= ready / 4       # the wait for the hand-off line stays far from the 90 s limit


def test_a_warmup_that_cannot_start_does_not_stop_the_service(monkeypatch):
    import agentic_os.knowledge.capabilities as c

    def no(*_a, **_k):
        raise RuntimeError("no threads")
    monkeypatch.setattr(c, "start_warm", no)
    assert local_serve._start_warm() is None
    local_serve._wait_warm(None)                                     # nothing to join, no error
