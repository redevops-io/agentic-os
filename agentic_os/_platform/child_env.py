"""The environment a child process starts with: a positive allowlist, not a copy of ours (standard library only).

``subprocess`` gives a child the parent's whole environment unless ``env=`` is passed. This process may hold provider
keys, cloud credentials, registry tokens or the platform's own secrets in its environment (``secrets.bootstrap`` exports
the managed secrets at start-up), and a child that does not need them should never see them.

``child_environment()`` builds the child's environment from names, never from a copy:

* the base set: ``PATH``, ``HOME``, the temporary directory, the locale and time zone, the XDG base directories, and on
  Windows the system variables a process needs to start (``SystemRoot``, ``ComSpec``, ``USERPROFILE``, ...);
* ``passthrough``: further variable NAMES the call site needs, copied from the parent when present. A name that looks
  like a credential, an agent socket or a credential file location is refused with ``ValueError``: the call site must
  not reach a secret by widening the allowlist;
* ``extra``: values the call site sets itself. A secret given here is visible in the code that launches the child,
  which is the point: it is a deliberate, reviewed exception.

What this is not: an environment allowlist is not isolation. The child still runs as the same user, can read the same
files (``~/.aws``, ``~/.kube/config``, ``~/.docker/config.json``, ...), can reach the same sockets and the same network.
It removes one route by which secrets reach a child (inheritance) and nothing else.
"""
from __future__ import annotations

import os
import re
from typing import Dict, Iterable, Mapping, Optional

_WINDOWS = os.name == "nt"

#: Names every child receives when the parent has them. None of them holds a secret.
BASE_NAMES = (
    "PATH", "HOME", "TMPDIR", "TMP", "TEMP",
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_NUMERIC", "LC_TIME", "LC_COLLATE", "LC_MONETARY", "TZ",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
)

#: Windows system variables a process needs to start (Python's random-number and network modules need ``SYSTEMROOT``).
WINDOWS_BASE_NAMES = (
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
)

#: Names that are never passed through, whatever the call site asks: agent sockets, credential file locations and
#: process-injection variables. ``extra`` can still set one deliberately.
REFUSED_NAMES = frozenset({
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
    "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "KUBECONFIG", "NETRC", "NPM_CONFIG_USERCONFIG",
    "GIT_ASKPASS", "SSH_ASKPASS", "SUDO_ASKPASS",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "PYTHONSTARTUP",
})

#: A variable whose name matches this is treated as a credential and refused as a passthrough.
_CREDENTIAL_NAME = re.compile(
    r"TOKEN|SECRET|PASSW|_PW$|PASSPHRASE|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|SIGNING_?KEY|CREDENTIAL|AUTH|COOKIE|SESSION|DSN"
    r"|^AWS_|^AZURE_|^ARM_CLIENT|^GOOGLE_APPLICATION|^GH_|^GITHUB_|^GITLAB_|^VAULT_|^TF_VAR_|^STRIPE_|^OP_|^CLOUDFLARE_|^CF_"
    r"|^DIGITALOCEAN_|^DO_|^HCLOUD_|^SNAPCRAFT_|^NPM_|^PYPI_|^TWINE_|^HF_|^HUGGING",
    re.IGNORECASE)


def looks_like_credential(name: str) -> bool:
    """True when ``name`` reads as a credential or a route to one (by name only; values are never inspected)."""
    return name.upper() in REFUSED_NAMES or bool(_CREDENTIAL_NAME.search(name))


def child_environment(*, passthrough: Iterable[str] = (), extra: Optional[Mapping[str, str]] = None,
                      environ: Optional[Mapping[str, str]] = None, home: bool = True) -> Dict[str, str]:
    """The environment for a child process: the base names, the ``passthrough`` names and ``extra``, nothing else.

    ``environ`` is the parent environment to read from (default ``os.environ``). ``home=False`` leaves out ``HOME`` (and
    ``USERPROFILE`` on Windows) for a child that must not look in the user's home directory by default. Raises
    ``ValueError`` when a ``passthrough`` name looks like a credential or a credential route (``looks_like_credential``)."""
    src = os.environ if environ is None else environ
    names = list(BASE_NAMES) + (list(WINDOWS_BASE_NAMES) if _WINDOWS else [])
    if not home:
        names = [n for n in names if n not in ("HOME", "USERPROFILE")]
    for name in passthrough:
        if looks_like_credential(name):
            raise ValueError(f"{name!r} looks like a credential or a route to one and cannot be passed through; "
                             "set it explicitly with extra= if the child really needs it")
        names.append(name)
    env: Dict[str, str] = {}
    lookup = _case_insensitive(src) if _WINDOWS else None
    for name in names:
        value = lookup.get(name.upper()) if lookup is not None else src.get(name)
        if value is not None:
            env[name] = value
    if "PATH" not in env and not _WINDOWS:
        env["PATH"] = "/usr/bin:/bin"
    env.update(extra or {})
    return env


def _case_insensitive(src: Mapping[str, str]) -> Dict[str, str]:
    """Windows variable names are case-insensitive (``SystemRoot`` and ``SYSTEMROOT`` are one variable)."""
    return {k.upper(): v for k, v in src.items()}
