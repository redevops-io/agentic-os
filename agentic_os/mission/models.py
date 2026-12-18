"""Thinking-model adapter for the Mission Planner.

The planner is where a model runs *inside Mission* — and once a Discovery Runtime
exists, meaning arrives already closed, so nothing here may re-read it (see
`planner.py` for the invariant). Production points it at the local, self-hosted
`RedHatAI/Qwen3-Coder-Next-NVFP4` (NVFP4, fits gpu0/48GB, thinking mode) via an OpenAI-compatible
endpoint — the same shape the agent apps already use. Dependency-free (urllib), with an injectable
transport so tests exercise parsing without a GPU.
"""
from __future__ import annotations

import os
import re

from .util import post_json, Transport


class OpenAICompatModel:
    """A `ThinkModel` (has .complete) over an OpenAI-compatible /chat/completions endpoint."""

    def __init__(self, base_url: str, model: str, api_key: str | None = None,
                 thinking: bool = True, temperature: float = 0.2, timeout: float = 90.0,
                 transport: Transport | None = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.thinking = thinking
        self.temperature = temperature
        self.timeout = timeout
        self.transport = transport

    def complete(self, prompt: str) -> str:
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": self.temperature,
        }
        if self.thinking:
            # local vLLM/llama.cpp servers gate reasoning via chat_template_kwargs; harmless if ignored
            body["chat_template_kwargs"] = {"enable_thinking": True}
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        data = post_json(f"{self.base_url}/chat/completions", body, headers, self.timeout, self.transport)
        return _content(data)

    @classmethod
    def from_env(cls, transport: Transport | None = None) -> "OpenAICompatModel | ThinkModelOverEgress | None":
        """The planner's model: ``MISSION_PLANNER_*`` (unchanged), else the canonical ``REDEVOPS_LLM_*`` names (agentic_os/llm_env.py), else
        in the installed desktop app the endpoint the person allowed for mission planning (role ``planner``, agentic_os/model_egress.py),
        through the egress audit. None: the offline template planner."""
        base = os.environ.get("MISSION_PLANNER_BASE_URL")
        thinking = os.environ.get("MISSION_PLANNER_THINKING", "1") != "0"
        if base:
            return cls(base, os.environ.get("MISSION_PLANNER_MODEL", "Qwen3-Coder-Next-NVFP4"), api_key=os.environ.get("MISSION_PLANNER_API_KEY"),
                       thinking=thinking, transport=transport)
        from agentic_os import llm_env
        from agentic_os.model_egress import normalize_base
        canonical = (os.environ.get(llm_env.BASE_URL) or "").strip()
        if canonical:
            m = llm_env.read()
            return cls(normalize_base(canonical) + "/v1", m.model or "Qwen3-Coder-Next-NVFP4", api_key=m.api_key or None, thinking=thinking,
                       transport=transport)
        if transport is not None:
            return None                                     # a test's transport is for an env-configured endpoint only
        return ThinkModelOverEgress.for_planner()


class ThinkModelOverEgress:
    """The planner's ``complete(prompt)`` over the endpoint the person authorized for mission planning in the installed desktop app: one
    attempt, audited by agentic_os/model_egress.py (endpoint, sizes, digest; never the content), the key read from the credential store now."""

    def __init__(self, chat: object):
        self._chat = chat

    @classmethod
    def for_planner(cls) -> "ThinkModelOverEgress | None":
        try:
            from pathlib import Path
            from agentic_os.model_egress import FILE, ModelEgress
            from agentic_os.user_context import store as _ucs
            directory = Path(_ucs.from_env().dir)
            if not (directory / FILE).exists():
                return None
            egress = ModelEgress(directory)
            d = egress.for_role("planner")
            if not d.permitted:
                return None
            return cls(egress.chat_model(d, parts={"planner": 1}))
        except Exception:                                   # noqa: BLE001 - no model: the template planner runs
            return None

    def complete(self, prompt: str) -> str:
        return self._chat.complete("", prompt) or ""       # type: ignore[attr-defined]


def _content(data: dict) -> str:
    try:
        msg = data["choices"][0]["message"]
        # some servers split reasoning out; if present, keep only the final content
        return msg.get("content") or msg.get("reasoning_content") or ""
    except (KeyError, IndexError, TypeError):
        return ""


_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


def strip_thinking(text: str) -> str:
    """Drop <think>…</think> reasoning blocks so JSON extraction sees only the answer."""
    return _THINK.sub("", text or "").strip()
