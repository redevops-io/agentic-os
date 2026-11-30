"""The child-process entry of ``isolated.extract_isolated``: parse ONE file and print ONE JSON object on stdout, nothing else.

Run as ``python -m agentic_os.knowledge.extract_worker PATH [--max-bytes N] [--limits JSON] [--cpu SECONDS] [--mem BYTES]`` or, in the
frozen sidecar, as ``redevops-sidecar extract-text PATH ...`` (same arguments, same output). The process is disposable: on POSIX it lowers
its own CPU-time and address-space limits first (best effort), so a hostile file that spins or balloons ends this process, not the app.
macOS ignores the address-space limit and Windows has none: there the parent enforces the memory cap (child_memory.py).
"""
from __future__ import annotations

import json
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .extract import ExtractResult, Limits, extract_text, skipped

USAGE = "usage: extract-text PATH [--max-bytes N] [--limits JSON] [--cpu SECONDS] [--mem BYTES]\n"


def parse_argv(argv: Sequence[str]) -> Optional[Tuple[str, Limits, int, int]]:
    """(path, limits, cpu seconds or 0, memory bytes or 0), or None when the arguments are not understood."""
    args, path, limits, cpu, mem = list(argv), None, Limits(), 0, 0
    try:
        while args:
            a = args.pop(0)
            if a == "--":
                if path is not None or len(args) != 1:
                    return None
                path = args.pop(0)
            elif a == "--max-bytes":
                limits = Limits.from_dict({**limits.to_dict(), "max_file_bytes": int(args.pop(0))})
            elif a == "--limits":
                limits = Limits.from_dict(json.loads(args.pop(0)))
            elif a == "--cpu":
                cpu = int(args.pop(0))
            elif a == "--mem":
                mem = int(args.pop(0))
            elif a.startswith("--") or path is not None:
                return None
            else:
                path = a
    except (IndexError, ValueError):
        return None
    return (path, limits, cpu, mem) if path else None


def apply_rlimits(cpu: int, mem: int) -> None:
    """Best effort (POSIX only, and macOS ignores RLIMIT_AS): a failure to lower a limit is not a reason to refuse to run."""
    try:
        import resource
    except ImportError:                                        # Windows: the parent's wall-clock kill is the limit
        return
    for which, value in ((getattr(resource, "RLIMIT_CPU", None), cpu), (getattr(resource, "RLIMIT_AS", None), mem)):
        if which is None or value <= 0:
            continue
        try:
            _soft, hard = resource.getrlimit(which)
            resource.setrlimit(which, (value if hard == resource.RLIM_INFINITY else min(value, hard), hard))
        except (ValueError, OSError):
            pass


def run(argv: Sequence[str], out: Any = None) -> int:
    parsed = parse_argv(argv)
    if parsed is None:
        sys.stderr.write(USAGE)
        return 2
    path, limits, cpu, mem = parsed
    apply_rlimits(cpu, mem)
    try:
        result: ExtractResult = extract_text(path, limits)
    except BaseException:                                      # noqa: BLE001 - MemoryError and the like: still one JSON object
        result = skipped("limit_exceeded")
    payload = json.dumps(result.to_dict(), ensure_ascii=False).encode("utf-8", "replace")
    stream = out if out is not None else sys.stdout.buffer
    stream.write(payload + b"\n")
    stream.flush()
    return 0


def main() -> int:                                             # pragma: no cover - exercised through the subprocess
    return run(sys.argv[1:])


if __name__ == "__main__":                                     # pragma: no cover
    sys.exit(main())
