"""Model-provider settings an operator (or Sidekick, on the operator's instruction) can change WITHOUT a restart.

Two things are kept apart on purpose:

* the **settings** (provider base URL, model name, which hosts count as inside the trust boundary, and a
  *reference* to the key) live in a small non-secret JSON file named by ``REDEVOPS_LLM_SETTINGS_FILE`` and are
  re-read on every model call;
* the **key itself** lives only in a secret store (Vault, KeePassXC, OS keyring, encrypted/plain file), resolved
  through the credential broker on every call. The settings file holds only the reference (``vault:llm/provider``).

Where the settings come from, first match wins:

1. the settings file named by ``REDEVOPS_LLM_SETTINGS_FILE`` (an operator's, unchanged);
2. in the installed desktop app only: the person's own choice in Settings > Models, the endpoint they allowed for their apps (it names the
   role ``apps``, or no role, agentic_os/model_egress.py), its key read from the credential store at the moment of use (``key_ref``
   ``installation:apps``). The person's choice wins over the shell's variables;
3. the environment, as before: ``REDEVOPS_LLM_BASE_URL``, ``REDEVOPS_LLM_MODEL`` and the key ``REDEVOPS_LLM_API_KEY``, else ``OPENAI_API_KEY``
   (agentic_os/llm_env.py: the key of the same family only). A suite service started by the desktop app gets these from the generated
   ``model.env`` (agentic_os/installation_config.py). In the desktop app this is the fallback when the person chose nothing.

An endpoint OUTSIDE the person's network is used by a governed app only when the person explicitly allowed it for their apps' records:
in the store, an outside authorization that includes ``app_state``; in the environment, ``REDEVOPS_LLM_ALLOW_EXTERNAL`` naming exactly that
base address. ``allow_external`` carries that consent; agentic_os/app/llm.py decides with it.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import warnings
from dataclasses import dataclass
from typing import Tuple
from urllib.parse import urlparse

from .._platform import files as _files

SETTINGS_FILE_ENV = "REDEVOPS_LLM_SETTINGS_FILE"
DEFAULT_MODEL = "DeepSeek-V4-Flash"


class SettingsError(ValueError):
    pass


class LLMKeyUnavailable(RuntimeError):
    """The settings name a key reference that could not be read (refused by the credential gate, absent, locked or unreadable). Raised
    instead of sending the request with a placeholder key. The message names the reference (a location, never a value); the reason
    code is in the log line ``agentic_os.secrets.resolve`` writes."""


@dataclass(frozen=True)
class LLMSettings:
    base_url: str = ""
    model: str = DEFAULT_MODEL
    key_ref: str = ""                      # "backend:namespace/path"; empty = use OPENAI_API_KEY from the environment
    in_boundary_hosts: Tuple[str, ...] = ()
    source: str = "env"                    # "env" | "file" | "installation"
    allow_external: str = ""               # the base address of an outside endpoint the person explicitly allowed for their apps ("" = none)
    endpoint_id: str = ""                  # source "installation": the person's endpoint (agentic_os/model_egress.py), for the egress audit
    categories: Tuple[str, ...] = ()       # source "installation": what the person allowed it to receive (its classification ceiling)
    max_classification: str = ""           # source "env": the ceiling the desktop wrote into the suite's model.env (llm_env.MAX_CLASSIFICATION)
    problem: str = ""                      # source "installation": the person's choice cannot be used now; no model is called (words to show)


INSTALLATION_REF = "installation:apps"


def _hosts() -> Tuple[str, ...]:
    return tuple(h.strip().lower() for h in os.environ.get("REDEVOPS_LLM_IN_BOUNDARY_HOSTS", "").split(",") if h.strip())


def _env_settings() -> LLMSettings:
    from agentic_os import llm_env
    from agentic_os.installation_config import in_desktop
    e = llm_env.read()
    # in the installed desktop app, consent to an outside endpoint is given in Settings > Models only, never by a shell variable
    return LLMSettings(base_url=e.base_url, model=e.model or DEFAULT_MODEL, key_ref="", in_boundary_hosts=_hosts(), source="env",
                       allow_external="" if in_desktop() else e.allow_external, max_classification=e.max_classification)


def _installation_settings() -> "LLMSettings | None":
    """The endpoint the person allowed for their apps in this installation's own store (an installed desktop app). Its address is the API
    base with ``/v1``, as the governed apps' transport appends only the chat path to it.

    None ONLY when the person chose no endpoint for their apps (or this is not the desktop app): then, and only then, the settings file and
    the environment answer. When they chose one that cannot be used now (its key cannot be read, its address needs their confirmation
    again), the answer is settings with no address and the reason in ``problem``: no model is called, and the shell's endpoint is never
    used in its place (review N-1)."""
    from agentic_os.installation_config import choice_from_store, in_desktop
    if not in_desktop():
        return None
    m, problem = choice_from_store("apps")
    if m is None or not m.app_state_allowed:
        if problem:
            return LLMSettings(base_url="", model=DEFAULT_MODEL, key_ref=INSTALLATION_REF, in_boundary_hosts=_hosts(), source="installation",
                               problem=problem)
        return None
    return LLMSettings(base_url=m.api_base, model=m.model or DEFAULT_MODEL, key_ref=INSTALLATION_REF, in_boundary_hosts=_hosts(),
                       source="installation", allow_external=m.api_base if m.boundary == "outside" else "", endpoint_id=m.endpoint_id,
                       categories=tuple(m.categories))


def _no_file_settings() -> LLMSettings:
    return _installation_settings() or _env_settings()


def model_settings_problem() -> str:
    """Why the governed apps make no model call although the person chose a model for them (in the desktop app), or ``""``."""
    st = _installation_settings()
    return st.problem if st is not None else ""


def settings_file_problem(path: str) -> "str | None":
    """Why this settings file is too exposed to be allowed to steer model traffic, or None when it is fine.

    **POSIX** keeps the long-standing rule exactly: only group- or world-*writable* is refused, so a 0644
    file provisioned by a configuration manager is accepted as it always was.

    **Windows** has no POSIX mode bits: `os.stat().st_mode` reports `0o666` for an ordinary writable file,
    so applying the POSIX rule there refuses *every* settings file and the caller silently falls back to the
    environment — a configured deployment that quietly stops honouring its own configuration. The question
    is asked the way the kernel's secret store already asks it (see `agentic_os/secrets/stores.py`): is this
    file private to the running user, judged on the ACL. It is stricter than the mode check would have been
    (a file others can *read* is also refused), and it answers the real question instead of a proxy for it.
    """
    if _files.HAS_POSIX_MODES:
        mode = os.stat(path).st_mode
        if mode & (stat.S_IWGRP | stat.S_IWOTH):
            return f"has mode {stat.S_IMODE(mode):04o}, which lets others write it"
        return None
    return _files.private_file_problem(path)


def load_llm_settings(path: "str | None" = None) -> LLMSettings:
    # in the installed desktop app the person's choice in Settings › Models wins over a settings file named by the shell (review N-4); a
    # caller that names a file itself (llm_admin, which edits that file) reads that file, so it never mistakes the choice for it (review R3-5)
    if path is None:
        inst = _installation_settings()
        if inst is not None:
            return inst
    path = (path if path is not None else os.environ.get(SETTINGS_FILE_ENV, "")).strip()
    if not path or not os.path.exists(path):
        return _env_settings()
    problem = settings_file_problem(path)
    if problem:
        # A settings file someone else can write could redirect model traffic and the key reference with it,
        # so it is refused and the environment answers instead. The refusal is said out loud: an operator
        # looking at a correct-looking settings file that the process quietly ignores has no way to find the
        # mismatch, which is how this went unnoticed on Windows for weeks.
        warnings.warn(f"agentic-os: ignoring LLM settings file {path}: {problem}", RuntimeWarning, stacklevel=2)
        return _env_settings()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return _env_settings()
    if not isinstance(d, dict):
        return _env_settings()
    env = _env_settings()
    hosts = d.get("in_boundary_hosts") or []
    return LLMSettings(
        base_url=str(d.get("base_url") or env.base_url), model=str(d.get("model") or env.model),
        key_ref=str(d.get("key_ref") or ""),
        in_boundary_hosts=tuple(sorted({str(h).strip().lower() for h in hosts if str(h).strip()} | set(env.in_boundary_hosts))),
        source="file", allow_external=env.allow_external)


def in_boundary_hosts(path: "str | None" = None) -> Tuple[str, ...]:
    """The hosts named as inside the trust boundary: the settings file's (when it may be used) and ``REDEVOPS_LLM_IN_BOUNDARY_HOSTS``.
    Read without the installation's own endpoint store, because that store asks this question while it reads itself."""
    path = (path if path is not None else os.environ.get(SETTINGS_FILE_ENV, "")).strip()
    env = _hosts()
    if not path or not os.path.exists(path) or settings_file_problem(path):
        return env
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return env
    hosts = d.get("in_boundary_hosts") if isinstance(d, dict) else None
    return tuple(sorted({str(h).strip().lower() for h in (hosts or []) if str(h).strip()} | set(env)))


def save_llm_settings(path: str, *, base_url: str, model: str, key_ref: str = "",
                      in_boundary_hosts: Tuple[str, ...] = ()) -> LLMSettings:
    """Validate and atomically write the settings (0600). Holds a key REFERENCE, never a key."""
    u = urlparse(base_url or "")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise SettingsError("base_url must be an http(s) URL")
    if not (model or "").strip():
        raise SettingsError("model is required")
    if key_ref:
        from agentic_os.secrets.resolve import parse_ref  # noqa: PLC0415
        parse_ref(key_ref)                                  # raises SecretReferenceError on a bad reference
    for h in in_boundary_hosts:
        if not h or "/" in h or " " in h:
            raise SettingsError(f"not a host name: {h!r}")
    data = {"base_url": base_url.rstrip("/"), "model": model.strip(), "key_ref": key_ref,
            "in_boundary_hosts": sorted({h.strip().lower() for h in in_boundary_hosts})}
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".llm-settings-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
        _files.make_private(tmp)                                     # 0600 on POSIX; a user-and-system-only DACL on Windows
        os.replace(tmp, path)                               # atomic: a reader sees the old or the new, never half
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return LLMSettings(base_url=data["base_url"], model=data["model"], key_ref=key_ref,
                       in_boundary_hosts=tuple(data["in_boundary_hosts"]), source="file")


def llm_api_key(settings: LLMSettings) -> str:
    """The key for THIS call: from the secret reference when one is set (resolved through the broker now, so a
    rotation is live; ``LLMKeyUnavailable`` when it cannot be read), else the environment's key of the same family (``REDEVOPS_LLM_API_KEY``,
    then ``OPENAI_API_KEY``), else the local-server sentinel ``EMPTY`` (no key configured)."""
    if settings.key_ref == INSTALLATION_REF:
        # the installation's own store: the key of the endpoint the person allowed for their apps, read from the credential store now. If the
        # choice changed since the settings were read, nothing is sent with another endpoint's key.
        from agentic_os.installation_config import model_from_store
        m = model_from_store("apps")
        if m is None or m.api_base != settings.base_url:
            raise LLMKeyUnavailable("the key of the model you allowed for your apps could not be read, so no request was sent")
        return m.api_key or "EMPTY"
    if settings.key_ref:
        from agentic_os.secrets.resolve import read_secret  # noqa: PLC0415
        value = read_secret(settings.key_ref)
        if value:
            return value
        # a reference is set but unreadable: no request goes out with a placeholder key, and no other credential is tried
        raise LLMKeyUnavailable(f"the model-provider key {settings.key_ref!r} could not be read, so no request was sent "
                                "(the reason code is in the agentic_os.secrets.resolve log)")
    from agentic_os import llm_env
    return llm_env.read().api_key or "EMPTY"                         # no key configured: a keyless local server


__all__ = ["LLMSettings", "SettingsError", "LLMKeyUnavailable", "SETTINGS_FILE_ENV", "load_llm_settings", "save_llm_settings", "llm_api_key"]
