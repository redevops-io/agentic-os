"""Entry point of the Projects server for the sidecar's ``serve`` and the ``agentic-os-projects`` console script.

``agentic_os.projects_api`` builds the app when it is imported, so an invalid ``PROJECTS_DRILLDOWN_*`` configuration
(``DrilldownConfigError``) surfaced as a Python traceback (and, in the frozen sidecar, a PyInstaller "Failed to execute script" line). The
refusal itself is right: exit 1, nothing bound, no launch code, no hand-off record. This wrapper keeps all of that and prints ONE line
on stderr: the error's own fixed text, which names the environment keys to set and never a value. Every other exception keeps its
traceback.
"""
from __future__ import annotations

import sys

MAX_LINE = 300


def refusal_line(err: BaseException) -> str:
    """``refusing to start: <first line of the message>``, at most MAX_LINE characters of message."""
    text = (str(err).strip().splitlines() or ["invalid configuration"])[0]
    return "refusing to start: " + text[:MAX_LINE]


def main() -> int:
    import os

    # Before anything can serve a file: content types that do not depend on the system's mime.types files, which the Mac App Store
    # sandbox may not let the process read (agentic_os/mime_types.py).
    from .mime_types import ensure_mime_types
    ensure_mime_types()
    from .mission.integrity import LogIntegrityError
    if os.environ.get("AGENTIC_OS_PACKAGED", "").strip() == "1":
        # The installed app: its saved approval records are checked BEFORE the import below, which opens them. A damaged or lost record is
        # said in words, to the launcher and on stderr, and nothing starts (agentic_os/approval_stores.py).
        from . import approval_stores
        found = approval_stores.inspect_startup(os.environ)
        if found.problems:
            from .agent_gateway.audit_store import startup_problem
            return approval_stores.refuse(found.problems, os.environ, startup_problem(os.environ.get("AGENT_GATEWAY_AUDIT_PATH", "").strip()))
        for note in found.notes:
            sys.stderr.write("redevops-sidecar: " + note + "\n")
        sys.stderr.flush()
    from .drilldown.mount import DrilldownConfigError
    try:
        from .projects_api import main as serve        # importing builds the app: a bad drill-down configuration raises here
    except DrilldownConfigError as e:
        sys.stderr.write(refusal_line(e) + "\n")
        sys.stderr.flush()
        return 1
    except LogIntegrityError as e:                         # an event log that may not be written: its text names the command that accepts it
        sys.stderr.write(f"refusing to start: {e}\n")
        sys.stderr.flush()
        return 1
    if os.environ.get("AGENTIC_OS_PACKAGED", "").strip() == "1":      # after the refusal above, so a refusal stays ONE line on stderr
        from .desktop_profile import posture_line
        sys.stderr.write(posture_line() + "\n")
        sys.stderr.flush()
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
