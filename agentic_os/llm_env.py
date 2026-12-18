"""One set of names for the model a process uses, with the older names still read.

Every part of the suite used its own variables for the same three things (an OpenAI-compatible base address, a model name and a key):
``REDEVOPS_LLM_*`` and ``OPENAI_API_KEY`` (governed apps), ``SIDEKICK_MODEL_*`` (hosted Sidekick), ``RDO_LLM_*`` (mission bootstrap),
``MISSION_PLANNER_*`` (the planner), ``REDEVOPS_LLM_KEY`` / ``CR_UPSTREAM_API_KEY`` (context-runtime), ``AGENT_LLM_KEY`` (agents),
``CHAT_LLM_*`` (growth assistant). The canonical names are:

    REDEVOPS_LLM_BASE_URL       the OpenAI-compatible base address (``http://127.0.0.1:8000`` or ``.../v1``: both are accepted)
    REDEVOPS_LLM_MODEL          the model id
    REDEVOPS_LLM_API_KEY        the key ("" or unset: a keyless local server)
    REDEVOPS_LLM_ALLOW_EXTERNAL the base address of an endpoint OUTSIDE the person's network that they explicitly allowed for their
                                apps' records (``agentic_os/model_egress.py`` authorization with ``allow_external`` and ``app_state``);
                                a governed app uses an outside endpoint only when this names exactly it

A reader takes the canonical name first, then the aliases in the order below. The generated environment of the suite
(:func:`suite_environment`, written by ``agentic_os/installation_config.py``) sets the canonical names AND every alias, so a service
that still reads an older name gets the same value.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Tuple

BASE_URL = "REDEVOPS_LLM_BASE_URL"
MODEL = "REDEVOPS_LLM_MODEL"
API_KEY = "REDEVOPS_LLM_API_KEY"
ALLOW_EXTERNAL = "REDEVOPS_LLM_ALLOW_EXTERNAL"

#: Older names, read after the canonical one, in this order.
BASE_URL_ALIASES: Tuple[str, ...] = ("SIDEKICK_MODEL_BASE_URL", "RDO_LLM_BASE_URL", "MISSION_PLANNER_BASE_URL", "OPENAI_BASE_URL", "CHAT_LLM_BASE_URL")
MODEL_ALIASES: Tuple[str, ...] = ("SIDEKICK_MODEL_NAME", "RDO_LLM_MODEL", "MISSION_PLANNER_MODEL", "CHAT_LLM_MODEL")
API_KEY_ALIASES: Tuple[str, ...] = ("OPENAI_API_KEY", "REDEVOPS_LLM_KEY", "SIDEKICK_MODEL_API_KEY", "RDO_LLM_API_KEY", "MISSION_PLANNER_API_KEY",
                                    "AGENT_LLM_KEY", "CR_UPSTREAM_API_KEY")
#: The placeholder some deployments put in a key variable for a keyless server: never sent as a key.
NO_KEY_PLACEHOLDERS = ("", "EMPTY", "none", "None", "-")


@dataclass(frozen=True)
class ModelEnv:
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    allow_external: str = ""
    base_url_from: str = ""            # which variable gave the address ("" = none)
    api_key_from: str = ""             # which variable gave the key (the name only, never the value)

    @property
    def configured(self) -> bool:
        return bool(self.base_url)


#: Every name :func:`read` looks at, spelled out (scripts/generate_sidecar_env_names.py finds the names a loop reads this way, so the
#: desktop launcher passes them to the sidecar).
_READ_NAMES = ("REDEVOPS_LLM_BASE_URL", "REDEVOPS_LLM_MODEL", "REDEVOPS_LLM_API_KEY", "REDEVOPS_LLM_ALLOW_EXTERNAL",
               "SIDEKICK_MODEL_BASE_URL", "RDO_LLM_BASE_URL", "MISSION_PLANNER_BASE_URL", "OPENAI_BASE_URL", "CHAT_LLM_BASE_URL",
               "SIDEKICK_MODEL_NAME", "RDO_LLM_MODEL", "MISSION_PLANNER_MODEL", "CHAT_LLM_MODEL",
               "OPENAI_API_KEY", "REDEVOPS_LLM_KEY", "SIDEKICK_MODEL_API_KEY", "RDO_LLM_API_KEY", "MISSION_PLANNER_API_KEY", "AGENT_LLM_KEY",
               "CR_UPSTREAM_API_KEY")


def _values(env: Mapping[str, str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for n in _READ_NAMES:
        out[n] = (env.get(n) or "").strip()
    return out


def _first(values: Mapping[str, str], names: Tuple[str, ...]) -> Tuple[str, str]:
    for n in names:
        if values.get(n):
            return values[n], n
    return "", ""


def read(env: Optional[Mapping[str, str]] = None, *, prefer: Tuple[str, ...] = ()) -> ModelEnv:
    """The model named by ``env`` (the process environment by default): canonical names first, then the aliases. ``prefer``: names a
    particular reader keeps reading FIRST for compatibility (for example the hosted Sidekick's ``SIDEKICK_MODEL_BASE_URL``)."""
    e = _values(os.environ if env is None else env)

    def order(canonical: str, aliases: Tuple[str, ...]) -> Tuple[str, ...]:
        mine = tuple(n for n in prefer if n in aliases or n == canonical)
        return mine + tuple(n for n in (canonical,) + aliases if n not in mine)
    base, base_from = _first(e, order(BASE_URL, BASE_URL_ALIASES))
    model, _ = _first(e, order(MODEL, MODEL_ALIASES))
    key, key_from = _first(e, order(API_KEY, API_KEY_ALIASES))
    if key in NO_KEY_PLACEHOLDERS:
        key = ""
    return ModelEnv(base_url=base, model=model, api_key=key, allow_external=e.get(ALLOW_EXTERNAL, ""), base_url_from=base_from,
                    api_key_from=key_from if key else "")


def suite_environment(*, base_url: str, model: str, api_key: str = "", allow_external: bool = False) -> Dict[str, str]:
    """The variables a separately started service gets: the canonical names and every alias, all with the same values.
    ``allow_external``: the person allowed this OUTSIDE endpoint for their apps' records; it is then named in ``REDEVOPS_LLM_ALLOW_EXTERNAL``."""
    out: Dict[str, str] = {BASE_URL: base_url, MODEL: model, API_KEY: api_key}
    for n in BASE_URL_ALIASES:
        out[n] = base_url
    for n in MODEL_ALIASES:
        out[n] = model
    for n in API_KEY_ALIASES:
        out[n] = api_key
    out[ALLOW_EXTERNAL] = base_url if allow_external else ""
    return out


def all_names() -> Tuple[str, ...]:
    return _READ_NAMES


assert set(_READ_NAMES) == {BASE_URL, MODEL, API_KEY, ALLOW_EXTERNAL, *BASE_URL_ALIASES, *MODEL_ALIASES, *API_KEY_ALIASES}


__all__ = ["ALLOW_EXTERNAL", "API_KEY", "API_KEY_ALIASES", "BASE_URL", "BASE_URL_ALIASES", "MODEL", "MODEL_ALIASES", "ModelEnv", "all_names", "read",
           "suite_environment"]
