"""The canonical names of the model a suite service uses, and the environment the desktop app generates for the suite.

The suite's services (governed apps started by the desktop app, context-runtime, agents) are told which model to use through four names:

    REDEVOPS_LLM_BASE_URL       the OpenAI-compatible API base, WITH its ``/v1`` (``http://127.0.0.1:8000/v1``), as the governed apps' transport
                                and the OpenAI SDKs expect it (the chat path follows the base)
    REDEVOPS_LLM_MODEL          the model id
    REDEVOPS_LLM_API_KEY        the key (unset: a keyless local server)
    REDEVOPS_LLM_ALLOW_EXTERNAL the base address of an endpoint OUTSIDE the person's network that they explicitly allowed for their apps'
                                records (``agentic_os/model_egress.py`` authorization with ``allow_external`` and ``app_state``); a governed
                                app uses an outside endpoint only when this names exactly it

A key is taken only from the same family of names as the address: ``REDEVOPS_LLM_API_KEY``, then ``OPENAI_API_KEY`` (the governed apps' key
before the canonical name existed, as before). The other products' own names (``SIDEKICK_MODEL_*`` for the hosted Sidekick, ``RDO_LLM_*`` for
the mission bootstrap, ``MISSION_PLANNER_*`` for the planner) are read only by their own readers, never paired with this family: an address of
one family never travels with a key of another.

:func:`suite_environment` is what the desktop app writes into the suite's ``model.env`` (agentic_os/installation_config.py): the canonical
names only, and only the ones that have a value, so that the file never blanks a key another ``env_file`` provides. A service that reads an
older name maps it in its own compose file.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, Mapping, Optional, Tuple

BASE_URL = "REDEVOPS_LLM_BASE_URL"
MODEL = "REDEVOPS_LLM_MODEL"
API_KEY = "REDEVOPS_LLM_API_KEY"
ALLOW_EXTERNAL = "REDEVOPS_LLM_ALLOW_EXTERNAL"
#: The most sensitive data class a service may send to this endpoint (a ``DataClassification`` value). The desktop app writes the ceiling of
#: what the person allowed the endpoint (their categories) into model.env; a governed app honours it. Unset: as before (a hosted deployment
#: is unchanged). A value that is not a data class allows only public data.
MAX_CLASSIFICATION = "REDEVOPS_LLM_MAX_CLASSIFICATION"
#: The ceiling written when the endpoint's categories do not give one: the classification of the apps' records.
DEFAULT_MAX_CLASSIFICATION = "customer_confidential"
#: The governed apps' key before the canonical name existed: read after ``REDEVOPS_LLM_API_KEY``, for ``REDEVOPS_LLM_BASE_URL`` only.
KEY_FALLBACK = "OPENAI_API_KEY"
#: The placeholder some deployments put in a key variable for a keyless server: never sent as a key.
NO_KEY_PLACEHOLDERS = ("", "EMPTY", "none", "None", "-")


@dataclass(frozen=True)
class ModelEnv:
    base_url: str = ""
    model: str = ""
    api_key: str = field(default="", repr=False)
    allow_external: str = ""
    api_key_from: str = ""             # which variable gave the key (the name only, never the value)
    max_classification: str = ""       # REDEVOPS_LLM_MAX_CLASSIFICATION as given ("" = not set)

    @property
    def configured(self) -> bool:
        return bool(self.base_url)


def read(env: Optional[Mapping[str, str]] = None) -> ModelEnv:
    """The model the canonical names describe in ``env`` (the process environment by default). The key comes from the same family only."""
    e = os.environ if env is None else env
    base = (e.get("REDEVOPS_LLM_BASE_URL") or "").strip()
    model = (e.get("REDEVOPS_LLM_MODEL") or "").strip()
    key, key_from = "", ""
    for n in ("REDEVOPS_LLM_API_KEY", "OPENAI_API_KEY"):
        v = (e.get(n) or "").strip()
        if v:
            key, key_from = v, n
            break
    if key in NO_KEY_PLACEHOLDERS:
        key, key_from = "", ""
    return ModelEnv(base_url=base, model=model, api_key=key, allow_external=(e.get("REDEVOPS_LLM_ALLOW_EXTERNAL") or "").strip(),
                    api_key_from=key_from, max_classification=(e.get("REDEVOPS_LLM_MAX_CLASSIFICATION") or "").strip().lower())


def api_base(url: str) -> str:
    """The OpenAI-compatible API base of an address, with exactly one ``/v1``: ``http://h:8000`` and ``http://h:8000/v1/`` both give
    ``http://h:8000/v1``. The stores keep addresses without it (agentic_os/model_egress.py ``normalize_base``)."""
    from agentic_os.model_egress import normalize_base
    return normalize_base(url) + "/v1" if (url or "").strip() else ""


def suite_environment(*, base_url: str, model: str, api_key: str = "", allow_external: bool = False,
                      max_classification: str = DEFAULT_MAX_CLASSIFICATION) -> Dict[str, str]:
    """The variables a separately started service gets: the canonical names that have a value (an empty one is left out, so that it never
    blanks a value another environment file gives). ``base_url`` may be given with or without ``/v1``; it is written with it.
    ``allow_external``: the person allowed this OUTSIDE endpoint for their apps' records; it is then named in ``REDEVOPS_LLM_ALLOW_EXTERNAL``."""
    base = api_base(base_url)
    if not base:
        return {}
    out: Dict[str, str] = {BASE_URL: base}
    if model:
        out[MODEL] = model
    if api_key:
        out[API_KEY] = api_key
    if allow_external:
        out[ALLOW_EXTERNAL] = base
    out[MAX_CLASSIFICATION] = (max_classification or DEFAULT_MAX_CLASSIFICATION).strip().lower()     # always: a reader never assumes SECRET
    return out


def all_names() -> Tuple[str, ...]:
    return (BASE_URL, MODEL, API_KEY, ALLOW_EXTERNAL, MAX_CLASSIFICATION)


__all__ = ["ALLOW_EXTERNAL", "API_KEY", "BASE_URL", "KEY_FALLBACK", "MODEL", "ModelEnv", "all_names", "api_base", "read", "suite_environment"]
