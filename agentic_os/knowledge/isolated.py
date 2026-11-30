"""Run the extractor in a disposable child process.

PDF and DOCX parsers are large, complex and fed attacker-controlled bytes, so a registered folder's files are parsed OUTSIDE the
sidecar's own process: the child has a scrubbed environment (no tokens, no home directory), no stdin, a private empty working directory,
lowered CPU and memory limits where the platform allows it, and a wall-clock deadline after which its whole process group is killed.
Its single JSON line on stdout is size-capped and validated; any deviation (garbage, too much output, a crash, a timeout) is a skipped
file with a stable reason. Nothing here raises into the caller and nothing opens a network connection.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from typing import Any, Dict, List, Optional

from .extract import ExtractResult, Limits, skipped

DEFAULT_TIMEOUT = 20.0
CHILD_MEMORY_BYTES = 2 * 1024 ** 3
_WINDOWS = os.name == "nt"


def build_command(path: str, limits: Limits, timeout: float) -> List[str]:
    """The child's argument vector (tests replace this to run a fake worker). ``--`` ends the options, so a file named ``--x`` is a path."""
    tail = ["--limits", json.dumps(limits.to_dict()), "--cpu", str(int(timeout) + 5), "--mem", str(CHILD_MEMORY_BYTES), "--", path]
    if getattr(sys, "frozen", False):                          # the PyInstaller sidecar re-executes itself
        return [sys.executable, "extract-text", *tail]
    return [sys.executable, "-m", "agentic_os.knowledge.extract_worker", *tail]


def child_env() -> Dict[str, str]:
    """A minimal allowlist; nothing of the parent's environment (tokens, API keys, HOME) is inherited."""
    env = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C"}
    if _WINDOWS:
        for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
            if os.environ.get(k):
                env[k] = os.environ[k]
    else:
        env["PATH"] = "/usr/bin:/bin"
    if not getattr(sys, "frozen", False):                      # a source checkout: let the child import the same package this process did
        import agentic_os
        env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(agentic_os.__file__)))
    return env


def _kill(proc: "subprocess.Popen[bytes]", group_alive: bool = False) -> None:
    try:
        if _WINDOWS:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        elif proc.returncode is None or group_alive:           # a reaped leader's id may be reused, unless its group still has members (the caller knows)
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:                                          # noqa: BLE001 - fall through to the direct kill
        pass
    try:
        proc.kill()
    except Exception:                                          # noqa: BLE001
        pass


def _parse(raw: bytes, limits: Limits) -> ExtractResult:
    try:
        d = json.loads(raw.decode("utf-8"))
        status, reason, text, loc = d["status"], d["reason"], d["text"], d["locator"]
        if (status not in ("ok", "skipped") or not isinstance(reason, str) or not isinstance(text, str) or not isinstance(loc, list)
                or not all(isinstance(x, list) and len(x) == 2 and all(isinstance(n, int) for n in x) for x in loc)):
            return skipped("malformed")
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return skipped("malformed")
    if status == "ok" and len(text) > limits.max_text_chars:
        return skipped("limit_exceeded")
    return ExtractResult(status, reason, text, loc)


def extract_isolated(path: str, limits: Limits = Limits(), timeout: float = DEFAULT_TIMEOUT) -> ExtractResult:
    """``extract_text(path, limits)`` in a child process; the same result, or a skip with reason ``limit_exceeded`` / ``malformed``."""
    path = os.path.abspath(path)                                # the child runs in its own empty directory
    cap = limits.max_text_chars * 4 + (1 << 20)                 # UTF-8 text plus the JSON envelope
    try:
        with tempfile.TemporaryDirectory(prefix="aos-extract-") as cwd:
            kwargs: Dict[str, Any] = {}
            if _WINDOWS:
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs["start_new_session"] = True              # own process group: the kill reaches a bootloader's child too
            proc = subprocess.Popen(build_command(path, limits, timeout), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=child_env(), cwd=cwd, close_fds=True, shell=False, **kwargs)
            buf = bytearray()
            over = threading.Event()

            def pump() -> None:
                try:
                    while True:
                        chunk = proc.stdout.read(65536)         # type: ignore[union-attr]
                        if not chunk:
                            return
                        buf.extend(chunk)
                        if len(buf) > cap:
                            over.set()
                            _kill(proc)
                            return
                except (OSError, ValueError):
                    return

            reader = threading.Thread(target=pump, name="extract-pump", daemon=True)
            reader.start()
            timed_out = False
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill(proc)
            reader.join(timeout=2)
            if reader.is_alive():                               # a descendant still holds the pipe: its group is alive, so the id is ours
                _kill(proc, group_alive=True)
                reader.join(timeout=2)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill(proc)
            if not reader.is_alive():
                try:
                    proc.stdout.close()                         # type: ignore[union-attr]
                except OSError:
                    pass
    except Exception:                                          # noqa: BLE001 - cannot spawn, cannot make a directory: unreadable, not a crash
        return skipped("unreadable")
    if timed_out or over.is_set():
        return skipped("limit_exceeded")
    code = proc.returncode
    if code is not None and code < 0 and not buf:               # killed by a signal (CPU or memory limit)
        return skipped("limit_exceeded")
    return _parse(bytes(buf), limits)
