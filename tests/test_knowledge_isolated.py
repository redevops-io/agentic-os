"""The extraction child process: same answer as in-process, killed on timeout, bounded output, scrubbed environment, never raises."""
from __future__ import annotations

import json
import os
import sys
import textwrap
import time

import pytest

from agentic_os.knowledge import isolated
from agentic_os.knowledge.extract import Limits, extract_text
from agentic_os.knowledge.isolated import extract_isolated
from tests._knowledge_fixtures import make_pdf, write_docx

POSIX = sys.platform != "win32"
PHRASE = "isolated pelican ledger"


def _fake(tmp_path, monkeypatch, body: str):
    """Replace the worker with a script of the test's own (``path`` is argv[-1])."""
    script = tmp_path / "fake_worker.py"
    script.write_text("import json, os, sys, time\npath = sys.argv[-1]\n" + textwrap.dedent(body))
    monkeypatch.setattr(isolated, "build_command", lambda path, limits, timeout: [sys.executable, str(script), path])


def test_real_worker_matches_in_process_for_text_pdf_and_docx(tmp_path):
    (tmp_path / "n.md").write_text(f"# t\n{PHRASE}\n", encoding="utf-8")
    write_docx(tmp_path / "d.docx", paragraphs=[PHRASE], table=[["a", "b"]])
    files = [tmp_path / "n.md", tmp_path / "d.docx"]
    try:
        import pypdf  # noqa: F401
        (tmp_path / "p.pdf").write_bytes(make_pdf([None, f"page {PHRASE}"]))
        files.append(tmp_path / "p.pdf")
    except ImportError:
        pass
    for f in files:
        direct, child = extract_text(str(f)), extract_isolated(str(f), timeout=60)
        assert child.status == "ok" and child == direct, f
        assert PHRASE in child.text


def test_skips_come_through_unchanged(tmp_path):
    (tmp_path / "b.txt").write_bytes(b"a\x00b")
    assert extract_isolated(str(tmp_path / "b.txt"), timeout=60).reason == "binary"
    assert extract_isolated(str(tmp_path / "gone.txt"), timeout=60).reason == "unreadable"
    write_docx(tmp_path / "x.docx", paragraphs=["x" * 3000])
    assert extract_isolated(str(tmp_path / "x.docx"), Limits(max_text_chars=100), timeout=60).reason == "limit_exceeded"


def test_a_worker_that_never_returns_is_killed_at_the_timeout(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "time.sleep(600)\n")
    t = time.monotonic()
    res = extract_isolated(str(tmp_path / "f.pdf"), timeout=1.0)
    assert res.status == "skipped" and res.reason == "limit_exceeded"
    assert time.monotonic() - t < 8


@pytest.mark.skipif(not POSIX, reason="process groups")
def test_the_whole_process_group_is_killed(tmp_path, monkeypatch):
    marker = tmp_path / "grandchild.pid"
    _fake(tmp_path, monkeypatch, f"""
        import subprocess
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        open({str(marker)!r}, "w").write(str(p.pid))
        time.sleep(600)
        """)
    res = extract_isolated(str(tmp_path / "f.pdf"), timeout=1.5)
    assert res.reason == "limit_exceeded"
    pid = int(marker.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
        try:                                                    # a zombie of a killed child is gone once its parent (also killed) is reaped by init
            if open(f"/proc/{pid}/stat").read().split()[2] == "Z":
                return
        except OSError:
            pass
    pytest.fail("the grandchild survived the kill")


def test_garbage_output_is_malformed(tmp_path, monkeypatch):
    for body in ('sys.stdout.write("this is not json")\n', 'sys.stdout.write("{}")\n', 'print(json.dumps({"status": "ok", "reason": "", "text": 5, "locator": []}))\n',
                 'print(json.dumps({"status": "weird", "reason": "", "text": "", "locator": []}))\n', 'print(json.dumps([1, 2]))\n',
                 'print(json.dumps({"status": "ok", "reason": "", "text": "t", "locator": [[1]]}))\n', 'sys.stdout.buffer.write(b"\\xff\\xfe\\x00")\n', ""):
        _fake(tmp_path, monkeypatch, body)
        res = extract_isolated(str(tmp_path / "f.pdf"), timeout=30)
        assert (res.status, res.reason) == ("skipped", "malformed"), body


def test_huge_output_is_cut_off(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, """
        chunk = b"x" * 65536
        for _ in range(2000):
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
        """)
    t = time.monotonic()
    res = extract_isolated(str(tmp_path / "f.pdf"), Limits(max_text_chars=1000), timeout=30)
    assert (res.status, res.reason) == ("skipped", "limit_exceeded") and time.monotonic() - t < 20


def test_text_longer_than_the_limit_is_refused_even_if_the_worker_returns_it(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, 'print(json.dumps({"status": "ok", "reason": "", "text": "y" * 5000, "locator": []}))\n')
    assert extract_isolated(str(tmp_path / "f.pdf"), Limits(max_text_chars=1000), timeout=30).reason == "limit_exceeded"


def test_crashes(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "sys.exit(3)\n")
    assert extract_isolated(str(tmp_path / "f.pdf"), timeout=30).reason == "malformed"
    if POSIX:
        _fake(tmp_path, monkeypatch, "import signal; os.kill(os.getpid(), signal.SIGKILL)\n")
        assert extract_isolated(str(tmp_path / "f.pdf"), timeout=30).reason == "limit_exceeded"
    monkeypatch.setattr(isolated, "build_command", lambda *a: [str(tmp_path / "no-such-executable")])
    assert extract_isolated(str(tmp_path / "f.pdf"), timeout=30).reason == "unreadable"


def test_the_child_cannot_see_the_parents_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_SECRET_FOR_TEST", "s3cr3t-value")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "another-secret")
    _fake(tmp_path, monkeypatch, """
        print(json.dumps({"status": "ok", "reason": "", "text": json.dumps(dict(os.environ)), "locator": [], "cwd": os.getcwd()}))
        """)
    res = extract_isolated(str(tmp_path / "f.pdf"), timeout=30)
    assert res.status == "ok"
    seen = json.loads(res.text)
    assert "FAKE_SECRET_FOR_TEST" not in seen and "AWS_SECRET_ACCESS_KEY" not in seen
    assert "s3cr3t-value" not in res.text and "another-secret" not in res.text
    assert "HOME" not in seen and set(seen) <= {"PATH", "LANG", "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONDONTWRITEBYTECODE", "PYTHONPATH", "SYSTEMROOT",
                                                  "WINDIR", "TEMP", "TMP", "__CF_USER_TEXT_ENCODING", "LC_CTYPE"}, set(seen)


def test_command_selection_and_option_terminator(tmp_path, monkeypatch):
    cmd = isolated.build_command("--looks-like-an-option.md", Limits(), 20.0)
    assert cmd[:3] == [sys.executable, "-m", "agentic_os.knowledge.extract_worker"] and cmd[-2:] == ["--", "--looks-like-an-option.md"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    frozen = isolated.build_command("a.pdf", Limits(), 20.0)
    assert frozen[:2] == [sys.executable, "extract-text"] and frozen[-2:] == ["--", "a.pdf"]


def test_a_file_whose_name_looks_like_an_option_is_read_as_a_file(tmp_path, monkeypatch):
    f = tmp_path / "--max-bytes.md"
    f.write_text(PHRASE)
    monkeypatch.chdir(tmp_path)
    assert extract_isolated("--max-bytes.md", timeout=60).text == PHRASE


def test_the_worker_arguments(tmp_path):
    from agentic_os.knowledge.extract_worker import parse_argv
    assert parse_argv([]) is None and parse_argv(["--bogus", "x"]) is None and parse_argv(["a", "b"]) is None and parse_argv(["--max-bytes"]) is None
    assert parse_argv(["--max-bytes", "x", "p"]) is None
    path, limits, cpu, mem = parse_argv(["--max-bytes", "10", "--cpu", "7", "--mem", "99", "--", "p.md"])
    assert (path, limits.max_file_bytes, cpu, mem) == ("p.md", 10, 7, 99)
