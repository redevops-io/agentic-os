"""The environment a child process starts with: a positive allowlist, not a copy of ours (standard library only).

``subprocess`` gives a child the parent's whole environment unless ``env=`` is passed. This process may hold provider
keys, cloud credentials, registry tokens or the platform's own secrets in its environment (``secrets.bootstrap`` exports
the managed secrets at start-up), and a child that does not need them should never see them.

``child_environment()`` builds the child's environment from names, never from a copy:

* the base set: ``PATH``, ``HOME``, the temporary directory, the locale and time zone, the XDG base directories, and on
  Windows the system variables a process needs to start (``SystemRoot``, ``ComSpec``, ``USERPROFILE``, ...);
* ``passthrough``: further variable NAMES the call site needs, copied from the parent when present. A name that
  ``refusal_reason`` refuses (a credential, a route to one, or a code-injection variable) raises ``ValueError``: no call
  site and no setting can reach a secret by widening the allowlist;
* ``extra``: values the call site sets itself. A secret given here is visible in the code that launches the child,
  which is the point: it is a deliberate, reviewed exception.

``configured_passthrough(tool)`` reads an operator setting, ``AGENTIC_OS_CHILD_ENV_<TOOL>``: a comma- or space-separated
list of further names for that one tool (for example font or Java settings a LibreOffice install needs). It is empty by
default, holds names only, and its names go through the same refusal rules, which no setting can override.

What this is not: an environment allowlist is not isolation. The child still runs as the same user, can read the same
files (``~/.aws``, ``~/.kube/config``, ``~/.docker/config.json``, ...), can reach the same sockets and the same network.
It removes one route by which secrets reach a child (inheritance) and nothing else.
"""
from __future__ import annotations

import os
import re
from typing import Dict, Iterable, Mapping, Optional, Tuple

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

#: Routes to a credential: agent and session-bus sockets, credential and config file locations.
CREDENTIAL_ROUTE_NAMES = frozenset({
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XAUTHORITY",
    "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "KUBECONFIG", "NETRC", "NPM_CONFIG_USERCONFIG", "PGPASSFILE",
    "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_WEB_IDENTITY_TOKEN_FILE", "AZURE_CONFIG_DIR",
    "CLOUDSDK_CONFIG", "GNUPGHOME", "PASSWORD_STORE_DIR", "RCLONE_CONFIG", "VAULT_CONFIG_PATH",
    "GIT_ASKPASS", "SSH_ASKPASS", "SUDO_ASKPASS", "MYSQL_PWD",
})

#: Variables that make a child load or run code it was not asked to (library preload, interpreter start-up, hooks).
INJECTION_NAMES = frozenset({
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "PYTHONINSPECT",
    "NODE_OPTIONS", "NODE_PATH", "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS",
    "PERL5OPT", "PERL5LIB", "PERLLIB", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS",
    "CLASSPATH", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_PROXY_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_EDITOR",
    "EDITOR", "VISUAL", "PAGER", "LESSOPEN", "LESSCLOSE", "IFS",
})
_INJECTION_PREFIX = re.compile(r"^(LD_|DYLD_|GIT_CONFIG|BASH_FUNC_)", re.IGNORECASE)

#: A name matching this reads as a credential (by name only; values are never inspected). Connection URLs and URIs
#: are included because they commonly embed a password.
_CREDENTIAL_NAME = re.compile(
    r"TOKEN|SECRET|PASSW|PASSPHRASE|PASSFILE|_PWD?$|_PASS$|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|SIGNING_?KEY|_KEY$"
    r"|_KEY_?FILE$|CREDENTIAL|(^|_)AUTH(_|$)|AUTHORIZATION|COOKIE|(^|_)SESSION(_?(TOKEN|KEY|ID|SECRET))?$|DSN"
    r"|_URL$|_URI$|^TF_VAR_|^OP_SERVICE_ACCOUNT|^OP_SESSION"
    r"|_PAT$|HMAC|JWT|BEARER|CONNECTION_?STRING|(^|_)KEYS?_(LIVE|TEST|PROD|V\d+)$|_KEYS$",
    re.IGNORECASE)

_SETTING_PREFIX = "AGENTIC_OS_CHILD_ENV_"


def refusal_reason(name: str) -> Optional[str]:
    """Why ``name`` may not be passed through to a child, or None when it may."""
    if not name or "=" in name or "\0" in name:
        return "not a valid environment variable name"
    upper = name.upper()
    if upper in CREDENTIAL_ROUTE_NAMES:
        return "a route to a credential (socket, credential or config file location)"
    if upper in INJECTION_NAMES or _INJECTION_PREFIX.search(upper):
        return "makes the child load or run code it was not asked to"
    if _CREDENTIAL_NAME.search(upper):
        return "reads as a credential"
    return None


def looks_like_credential(name: str) -> bool:
    """True when ``name`` is refused as a passthrough (credential, credential route or code-injection variable)."""
    return refusal_reason(name) is not None


def configured_passthrough(tool: str, environ: Optional[Mapping[str, str]] = None) -> Tuple[str, ...]:
    """The extra names an operator allowed for ``tool`` with ``AGENTIC_OS_CHILD_ENV_<TOOL>`` (comma- or space-separated).
    Empty when unset. Raises ``ValueError`` naming the setting when one of its names is refused."""
    src = os.environ if environ is None else environ
    setting = _SETTING_PREFIX + tool.upper()
    names = tuple(n for n in re.split(r"[,\s]+", src.get(setting, "")) if n)
    for name in names:
        reason = refusal_reason(name)
        if reason:
            raise ValueError(f"{setting}: {name!r} cannot be passed to a child process: {reason}")
    return names


def child_environment(*, passthrough: Iterable[str] = (), extra: Optional[Mapping[str, str]] = None,
                      environ: Optional[Mapping[str, str]] = None, home: bool = True) -> Dict[str, str]:
    """The environment for a child process: the base names, the ``passthrough`` names and ``extra``, nothing else.

    ``environ`` is the parent environment to read from (default ``os.environ``). ``home=False`` leaves out ``HOME`` (and
    ``USERPROFILE`` on Windows) for a child that must not look in the user's home directory by default. Raises
    ``ValueError`` when a ``passthrough`` name is refused (``refusal_reason``) or an ``extra`` name is not a valid
    variable name. On Windows, where names are case-insensitive, every key is upper-cased so no two keys collide."""
    src = os.environ if environ is None else environ
    names = list(BASE_NAMES) + (list(WINDOWS_BASE_NAMES) if _WINDOWS else [])
    if not home:
        names = [n for n in names if n not in ("HOME", "USERPROFILE")]
    for name in passthrough:
        reason = refusal_reason(name)
        if reason:
            raise ValueError(f"{name!r} cannot be passed through to a child process ({reason}); "
                             "set it explicitly with extra= if the child really needs it")
        names.append(name)
    env: Dict[str, str] = {}
    if _WINDOWS:
        lookup = {k.upper(): v for k, v in src.items()}
        for name in names:
            if name.upper() in lookup:
                env[name.upper()] = lookup[name.upper()]
    else:
        for name in names:
            value = src.get(name)
            if value is not None:
                env[name] = value
        env.setdefault("PATH", "/usr/bin:/bin")
    for name, value in (extra or {}).items():
        if not name or "=" in name or "\0" in name:
            raise ValueError(f"{name!r} is not a valid environment variable name")
        env[name.upper() if _WINDOWS else name] = value
    return env
