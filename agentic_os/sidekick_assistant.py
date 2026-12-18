"""Sidekick's model-assisted fallback — it only CHOOSES among the app's own help entries; it never writes an answer.

The curated :mod:`agentic_os.stack_knowledge` FAQ is deterministic and exact: a confident keyword match always wins and is returned verbatim, so security/credential
claims never touch a model. This module handles only what the FAQ *misses* (paraphrases and long-tail questions), and it does so by letting a model CHOOSE which curated
entry answers: it is shown the entries with their identifiers and replies with identifiers (``{"topics": ["credentials"]}``). The app shows the curated text of the chosen
entry, as written. NO character the model writes is ever shown: it cannot claim a capability, a certification, or anything about this installation (what is connected,
running, waiting or approved), in any language or format, because it has no channel to say a word. When it chooses nothing, or anything it was not offered, the caller keeps
its safe generic fallback.

Provider-agnostic and local-first by design (mirrors the stack's own answer about where the AI runs): the model is an injected :class:`ChatModel` seam. A deployment wires
whatever inference it has, a local vLLM/Ollama endpoint by default, via :func:`sidekick_model_from_env`. With no model configured the fallback is a no-op (``None``).
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Optional, Protocol, Tuple

from agentic_os.stack_knowledge import KnowledgeEntry, knowledge


class ChatModel(Protocol):
    """Minimal chat seam: system + user prompt in, assistant text out. Implementations MUST NOT
    raise — return ``""`` on any failure so the assistant degrades to the safe generic fallback."""

    def complete(self, system: str, user: str) -> str: ...


@dataclass(frozen=True)
class GroundedAnswer:
    """The entries the model chose. ``text`` is the curated text of those entries, as written by the app; ``topic`` is the first one's topic."""
    text: str
    sources: Tuple[str, ...] = ()
    via_model: bool = True
    topic: str = ""
    entry_ids: Tuple[str, ...] = ()


MAX_ENTRIES = 2                      # how many help entries a model may choose

SYSTEM_PROMPT = (
    "You help a person find which entry of this application's built-in help answers their question. You are given the entries, each with an identifier.\n"
    "RULES:\n"
    f"1. Reply with ONE JSON object and nothing else, like {{\"topics\": [\"credentials\"]}}: the identifiers of the entries that answer the question, at most {MAX_ENTRIES}, "
    "only identifiers that appear below. If no entry answers it, reply {\"topics\": []}.\n"
    "2. Anything else you write is discarded and shown to nobody: you cannot add words, a summary or an opinion.\n"
    "3. The entries describe how the application works in general. They say nothing about what is connected, running, waiting or decided in this installation: do not choose an "
    "entry because the question asks about that.")


def _facts_block(entries: Tuple[KnowledgeEntry, ...]) -> str:
    return "\n\n".join(f"[{e.id}] ({e.topic})\nQ: {e.question}\nA: {e.answer}" for e in entries)


def build_user_prompt(question: str, ctx: Optional[Dict[str, Any]] = None,
                      entries: Optional[Tuple[KnowledgeEntry, ...]] = None) -> str:
    """The message: every help entry (the corpus is small, so there is no retrieval step to miss the relevant one), where the person is looking, and the question."""
    entries = knowledge() if entries is None else entries
    ctx = ctx or {}
    where = ctx.get("section") or ctx.get("objectRef") or ""
    ctx_line = f"\nThe user is currently looking at: {where}.\n" if where else "\n"
    return (f"HELP ENTRIES (choose among these identifiers only):\n\n{_facts_block(entries)}\n\n"
            f"{ctx_line}"
            f"User question: {question}\n\n"
            "Reply with the JSON object only.")


@dataclass
class GroundedSidekick:
    """Answers an out-of-FAQ question by letting a model choose among the curated entries, via an injected model.

    Only invoked on the FALLBACK path (the deterministic KB found no confident match). With no model, or when the model chooses nothing usable, it returns ``None`` so the
    caller keeps its safe generic fallback."""

    model: Optional[ChatModel] = None

    def answer(self, question: str, ctx: Optional[Dict[str, Any]] = None) -> Optional[GroundedAnswer]:
        if self.model is None or not (question or "").strip():
            return None
        from agentic_os.knowledge.answer import read_identifiers
        raw = ""
        try:
            raw = (self.model.complete(SYSTEM_PROMPT, build_user_prompt(question, ctx)) or "").strip()
        except Exception:
            raw = ""      # a well-behaved ChatModel shouldn't raise, but never let it break the reply
        if not raw:
            return None
        by_id = {e.id: e for e in knowledge()}         # this build's entries: the model chooses among what this build may say
        ids, _why = read_identifiers(raw, by_id, MAX_ENTRIES, key="topics")
        if not ids:
            return None
        order = list(by_id)
        chosen = [by_id[i] for i in sorted(ids, key=order.index)]          # the app's order, not the model's
        return GroundedAnswer(text="\n\n".join(e.answer for e in chosen), sources=tuple(e.source for e in chosen), via_model=True,
                              topic=chosen[0].topic, entry_ids=tuple(e.id for e in chosen))


#: the finish reasons a server may report; anything else is recorded as "other" (the value comes from the server and goes into a log)
_FINISH = ("stop", "length", "content_filter", "tool_calls", "function_call", "eos", "end_turn")
#: finish reasons that mean the answer is not a whole one: nothing of it is used
_UNFINISHED = ("length", "content_filter", "tool_calls", "function_call")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is reported (an HTTP error), never followed: the request carries the endpoint's key, which must not travel to another host."""

    def redirect_request(self, *a: Any, **kw: Any) -> None:
        return None


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect())


def _urlopen(req: urllib.request.Request, timeout: float):
    """Open ``req`` without following a redirect (the model client's one way out)."""
    return _NO_REDIRECT.open(req, timeout=timeout)


class OpenAICompatModel:
    """A ChatModel over any OpenAI-compatible /v1/chat/completions endpoint (local vLLM, Ollama,
    llama.cpp, …). Dependency-free (stdlib urllib). Extracts the final ``content`` and ignores a
    reasoning model's ``reasoning_content``. Returns ``""`` on any error — an unreachable address, a body that is cut short, a reply that
    did not finish (``finish_reason`` ``length`` or the like), a reply that is not a completion — so the fallback is safe: nothing partial is ever returned."""

    def __init__(self, base_url: str, model: str = "", *, api_key: str = "",
                 timeout: float = 60.0, max_tokens: int = 1024, temperature: float = 0.1) -> None:
        u = base_url.strip().rstrip("/")
        for tail in ("/chat/completions", "/v1"):          # the client adds its own path; an address given with it would double it
            if u.endswith(tail):
                u = u[: -len(tail)].rstrip("/")
        self.base_url = u
        self.model = model
        self.last_call: Dict[str, Any] = {}
        self.api_key = api_key
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.temperature = temperature

    def _resolve_model(self) -> str:
        if self.model:
            return self.model
        try:                                     # discover the served model id if none configured
            req = urllib.request.Request(f"{self.base_url}/v1/models")
            if self.api_key:
                req.add_header("Authorization", f"Bearer {self.api_key}")
            with _urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            self.model = (data.get("data") or [{}])[0].get("id", "") or "default"
        except Exception:
            self.model = "default"
        return self.model

    def _post(self, payload: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(f"{self.base_url}/v1/chat/completions", data=body, headers={"Content-Type": "application/json"})
        if self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        t0 = time.monotonic()
        info: Dict[str, Any] = {"reason": "empty", "finish": "", "prompt_tokens": 0, "completion_tokens": 0}
        out = ""
        try:
            with _urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            out = (msg.get("content") or "").strip()      # final answer only, not reasoning_content
            usage = data.get("usage") or {}
            fin = str(choice.get("finish_reason") or "")
            info.update(finish=fin if fin in _FINISH else ("other" if fin else ""), prompt_tokens=int(usage.get("prompt_tokens") or 0),
                        completion_tokens=int(usage.get("completion_tokens") or 0))
            if fin in _UNFINISHED:
                # an answer that did not end is not an answer: none of it is returned, whatever it already says
                info["reason"] = "length" if fin == "length" else "unfinished"
                out = ""
            else:
                info["reason"] = "ok" if out else "empty"
        except urllib.error.HTTPError as e:
            info["reason"] = f"http_{e.code}"
        except (TimeoutError, socket.timeout):
            info["reason"] = "timeout"
        except urllib.error.URLError as e:
            info["reason"] = "timeout" if isinstance(e.reason, (TimeoutError, socket.timeout)) else "unreachable"
        except http.client.IncompleteRead:
            info["reason"] = "cut"                      # the connection ended before the body the headers promised
        except (ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
            info["reason"] = "malformed"
        except OSError:
            info["reason"] = "unreachable"
        info["ms"] = int((time.monotonic() - t0) * 1000)
        return out, info

    def complete(self, system: str, user: str) -> str:
        payload = {
            "model": self._resolve_model(),
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
        }
        if self.base_url in _NO_THINKING:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        out, info = self._post(payload)
        info["calls"] = 1
        if info["reason"] == "length" and self.base_url not in _NO_THINKING:
            # A model that thinks before it answers spent its whole output budget on the thinking (measured: 13 of 17 document questions at 1,024 tokens, 10 at 2,048, 3 at
            # 4,096, and 17 of 17 in about 120 tokens with thinking off). More budget is not the remedy; the answer here is read from passages and needs no thinking. Ask once
            # with thinking off, and remember that this address needed it. A server that does not know the field answers with an error, and the first result stands.
            retry = dict(payload, chat_template_kwargs={"enable_thinking": False})
            out2, info2 = self._post(retry)
            info["calls"] = 2
            info["prompt_tokens"] += info2["prompt_tokens"]
            info["completion_tokens"] += info2["completion_tokens"]
            info["ms"] += info2["ms"]
            if out2:
                _NO_THINKING.add(self.base_url)
                out, info["reason"], info["finish"], info["retried_without_thinking"] = out2, "ok", info2["finish"], True
        self.last_call = info
        return out


# addresses whose model spent its output budget thinking and answered once thinking was switched off (kept for this run of the app only)
_NO_THINKING: set = set()


def sidekick_model_from_env(env: Optional[Dict[str, str]] = None) -> Optional[ChatModel]:
    """Build the Sidekick fallback model from the deployment's environment, or ``None`` if unset.

    ``SIDEKICK_MODEL_BASE_URL`` — an OpenAI-compatible base (e.g. http://127.0.0.1:8000).
    ``SIDEKICK_MODEL_NAME`` — optional model id (auto-discovered from /v1/models if omitted).
    ``SIDEKICK_MODEL_API_KEY`` — optional bearer token for gated endpoints.
    Only these names: an address is never paired with a key of another family, and the canonical ``REDEVOPS_LLM_*`` names (the governed
    apps' and the suite's, agentic_os/llm_env.py) do not start a hosted Sidekick. The installed desktop app does not use this: it asks only
    endpoints the person authorized."""
    e = env if env is not None else os.environ
    base = (e.get("SIDEKICK_MODEL_BASE_URL") or "").strip()
    if not base:
        return None
    return OpenAICompatModel(base, (e.get("SIDEKICK_MODEL_NAME") or "").strip(), api_key=(e.get("SIDEKICK_MODEL_API_KEY") or "").strip())


def make_grounded_sidekick(env: Optional[Dict[str, str]] = None) -> GroundedSidekick:
    """A GroundedSidekick wired to the env-configured model (or a no-op one if none configured)."""
    return GroundedSidekick(model=sidekick_model_from_env(env))
