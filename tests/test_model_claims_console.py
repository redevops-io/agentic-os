"""The model-claims acceptance script prints questions in several languages. On a Windows console (cp1252) that printed with an exception and ended the run
(found on the Windows runners in the first 0.1.10 candidate acceptance). The script now writes UTF-8 with replacement; this pins it on every OS."""
from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "packaging" / "acceptance"))
spec = importlib.util.spec_from_file_location("model_claims_acc", REPO / "packaging" / "acceptance" / "model_claims.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)


def test_a_cp1252_console_cannot_end_the_run_on_a_check_in_another_language(monkeypatch):
    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", console)
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict", write_through=True))
    try:
        console.write("没有")                                           # what it did before: an exception on this console
        raised = False
    except UnicodeEncodeError:
        raised = True
    assert raised
    mc.utf8_output()
    mc.RESULTS.clear()
    assert mc.check("repro '没有待批准的请求 Ничего لا يوجد': ok", True) is True
    assert mc.check("repro 'ä ö ü é': fail", False, "没有") is False
    sys.stdout.flush()
    out = raw.getvalue().decode("utf-8")
    assert "没有待批准的请求" in out and "Ничего" in out and out.count("\n") == 2


def test_a_stream_that_cannot_be_reconfigured_is_left_as_it_is(monkeypatch):
    monkeypatch.setattr(sys, "stdout", io.StringIO())                   # no reconfigure method: pytest's capture, a pipe object
    mc.utf8_output()
