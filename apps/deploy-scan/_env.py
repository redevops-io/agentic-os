"""The environment of a scanner's child process: named variables only, never a copy of this server's environment.

This package has no dependencies beyond the standard library, so it keeps its own short allowlist (the platform's
equivalent is ``agentic_os._platform.child_env``). A scanner that needs no credential (``nmap``) gets the search path,
the home and temporary directories, the locale and, on Windows, the system variables a process needs to start. An
allowlist is not isolation: the child still runs as the same user and can read the same files.
"""
from __future__ import annotations

import os

_BASE = ("PATH", "HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "LC_CTYPE", "TZ")
_WINDOWS_BASE = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                 "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)")


def tool_environment() -> dict:
    names = _BASE + (_WINDOWS_BASE if os.name == "nt" else ())
    if os.name == "nt":
        upper = {k.upper(): v for k, v in os.environ.items()}
        return {n: upper[n] for n in names if n in upper}
    env = {n: os.environ[n] for n in names if n in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin")
    return env
