"""The environment of an operator's command-line tool (terraform, ansible, sky, the compliance scanner): the allowlist,
the tool's own non-secret settings, and the credentials the deployment names for it, read from the secret store.

An operator that drives a cloud needs that cloud's credential. It used to take it, and everything else, from the
environment it inherited. Now ``AGENTIC_OS_<TOOL>_CREDENTIALS`` names each variable the tool receives and where its value
lives, as ``NAME=reference`` pairs separated by commas or blanks::

    AGENTIC_OS_INFRA_CREDENTIALS="AWS_ACCESS_KEY_ID=keepassxc:Redevops/aws-id AWS_SECRET_ACCESS_KEY=keepassxc:Redevops/aws-key"

A reference is the one ``secrets.resolve`` reads (``file:``, ``keyring:``, ``vault:``, ``keepassxc:`` or ``env:NAME``,
which reads a variable of this process by name). Each is read through the credential broker for this one launch and set
in the child's environment under its name; nothing else of this process's environment reaches the tool beyond the
allowlist (``agentic_os._platform.child_env``) and the tool's non-secret settings (region, profile, proxy, ...).

Fail closed, never silent:

* a reference that cannot be read stops the launch with an error naming the setting and the variable;
* when the setting is unset and this process's environment holds a credential the tool used to inherit (for terraform:
  ``AWS_SECRET_ACCESS_KEY``, ``ARM_CLIENT_SECRET``, ``TF_VAR_*``, ...), the launch stops and the error names those
  variables and the setting to name them in. ``AGENTIC_OS_<TOOL>_CREDENTIALS=none`` says the tool needs no credential
  from this process (for example it reads ``~/.aws/credentials`` itself through ``HOME``).

What this is not: the tool still runs as the same user and can read that user's credential files (``~/.aws``,
``~/.azure``, ``~/.config/gcloud``, ``~/.kube``, ``~/.ssh``); an environment allowlist removes inheritance, not access.
"""
from __future__ import annotations

import re
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from agentic_os._platform.child_env import (INJECTION_NAMES, _INJECTION_PREFIX, child_environment, configured_passthrough,
                                            looks_like_credential)

#: proxies and certificate authorities any of these tools may need to reach a cloud API (no credential)
NETWORK_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "SSL_CERT_FILE",
                 "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "AWS_CA_BUNDLE")
#: where the docker CLI finds its daemon (passed by name to a tool that runs docker; the daemon decides what it may do)
DOCKER_NAMES = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY")

NONE = "none"


class OperatorCredentialError(RuntimeError):
    """The tool was not started: a named credential could not be read, or credentials it used to inherit are unnamed."""


def setting_name(tool: str) -> str:
    return f"AGENTIC_OS_{tool.upper()}_CREDENTIALS"


def _injects_code(name: str) -> bool:
    upper = name.upper()
    return upper in INJECTION_NAMES or bool(_INJECTION_PREFIX.search(upper))


def parse_credentials(tool: str, value: str) -> List[Tuple[str, str]]:
    """``NAME=reference`` pairs of the setting; [] for unset or ``none``. Raises ``OperatorCredentialError`` naming the
    setting and the item's position for a malformed pair or reference. The error never repeats the item's text: an
    operator may have pasted the secret itself where a reference belongs."""
    from agentic_os.secrets.resolve import SecretReferenceError, parse_ref  # noqa: PLC0415
    setting = setting_name(tool)
    text = (value or "").strip()
    if not text or text.lower() == NONE:
        return []
    items = [t for t in re.split(r"[,\s]+", text) if t]
    pairs = []
    for i, item in enumerate(items, 1):
        where = f"{setting}: item {i} of {len(items)}"
        name, sep, ref = item.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or not ref:
            raise OperatorCredentialError(f"{where} is not NAME=reference (backend:namespace/path or env:NAME)")
        try:
            parse_ref(ref)
        except SecretReferenceError:
            raise OperatorCredentialError(f"{where}: the reference is not backend:namespace/path or env:NAME") from None
        if _injects_code(name):
            raise OperatorCredentialError(f"{where}: {name} makes the tool load or run other code and is never passed")
        pairs.append((name, ref))
    return pairs


def unnamed_inherited_credentials(environ: Mapping[str, str], prefixes: Iterable[str]) -> List[str]:
    """The variables of ``environ`` the tool used to inherit as credentials: a name under one of ``prefixes`` that reads
    as a credential. Names only."""
    pre = tuple(p.upper() for p in prefixes)
    return sorted(n for n in environ if n.upper().startswith(pre) and looks_like_credential(n) and environ.get(n))


def operator_environment(tool: str, *, settings: Iterable[str] = (), inherited_prefixes: Iterable[str] = (),
                         extra: Optional[Mapping[str, str]] = None, environ: Optional[Mapping[str, str]] = None,
                         read: Optional[Callable[..., Optional[str]]] = None) -> Dict[str, str]:
    """The environment for one launch of ``tool``: the allowlist, the non-secret ``settings`` names (plus the names an
    operator allowed with ``AGENTIC_OS_CHILD_ENV_<TOOL>``), ``extra``, and every credential named in
    ``AGENTIC_OS_<TOOL>_CREDENTIALS`` read now from the secret store. Raises ``OperatorCredentialError`` (see module doc)."""
    import os  # noqa: PLC0415
    src = os.environ if environ is None else environ
    setting = setting_name(tool)
    raw = src.get(setting, "")
    pairs = parse_credentials(tool, raw)
    if not raw.strip():
        stale = unnamed_inherited_credentials(src, inherited_prefixes)
        if stale:
            raise OperatorCredentialError(
                f"{tool.lower()} no longer inherits credentials from this process's environment, and {setting} is not set. "
                f"This environment has {', '.join(stale)}: name each one the tool needs in {setting} as NAME=reference "
                f"(for example {stale[0]}=env:{stale[0]} to keep reading it from this environment, or a keepassxc:/file:/"
                f"vault: reference), or set {setting}={NONE} if the tool needs none of them (docs/SECRETS.md).")
    try:
        names = tuple(settings) + configured_passthrough(tool, environ=src)
    except ValueError as e:
        raise OperatorCredentialError(str(e)) from None
    if read is None:
        from agentic_os.secrets.resolve import read_secret as read  # noqa: PLC0415
    values: Dict[str, str] = dict(extra or {})
    for i, (name, ref) in enumerate(pairs, 1):
        try:
            value = read(ref, purpose=f"{tool.lower()}-operator", capability=f"{tool.lower()}.run")
        except Exception as e:  # noqa: BLE001 - an unknown backend, a store that is not set up: fail closed, by type only
            value, why = None, f"the store could not be opened ({type(e).__name__})"
        else:
            why = "absent, locked or refused; the reason code is in the agentic_os.secrets.resolve log"
        if not value:
            raise OperatorCredentialError(
                f"{setting}: the reference for {name} (item {i} of {len(pairs)}) could not be read ({why}); the "
                f"{tool.lower()} command was not run")
        values[name] = value
    try:
        return child_environment(passthrough=names, extra=values, environ=src)
    except ValueError as e:
        raise OperatorCredentialError(str(e)) from None
