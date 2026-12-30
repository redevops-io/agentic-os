"""Sidekick's model-assisted fallback — it only CHOOSES among the app's own help entries; it never writes an answer.

The curated :mod:`agentic_os.stack_knowledge` FAQ is deterministic and exact: a confident keyword match always wins and is returned verbatim, so security/credential
claims never touch a model. This module handles only what the FAQ *misses* (paraphrases and long-tail questions), and it does so by letting a model CHOOSE which curated
entry answers: it is shown the entries with their identifiers and replies with identifiers (``{"topics": ["credentials"]}``). The app shows the curated text of the chosen
entry, as written. NO character the model writes is ever shown: it cannot claim a capability, a certification, or anything about this installation (what is connected,
running, waiting or approved), in any language or format, because it has no channel to say a word. When it chooses nothing, or anything it was not offered, the caller keeps
its safe generic fallback.

Provider-agnostic and local-first by design (mirrors the stack's own answer about where the AI runs): the model is an injected :class:`ChatModel` seam. A deployment wires
whatever inference it has, a local vLLM/Ollama endpoint by default, via :func:`sidekick_model_from_env`. With no model configured the fallback is a no-op (``None``).

Context. The model is shown the RELEVANT entries, not all of them, packed into the context window of the model that answers (:func:`plan_user_prompt`). Context
Runtime ranks the entries for the question (its BM25 retriever) and packs them into the budget (its structural compressor); the budget is the window less the
mandatory instructions, the question and where the person is looking, the conversation and tool definitions (none on this path) and the tokens kept for the reply.
The window is what the endpoint reports (:meth:`OpenAICompatModel.context_window`) or :data:`DEFAULT_CONTEXT_WINDOW`; a server that still refuses the prompt as too
long is asked once more with half. :meth:`GroundedSidekick.consult` says what happened: ``answered``, ``no_match`` (the model chose no entry), ``failed`` with a
reason (unreachable, refused key, missing model, rate limit, context too small, a reply that cannot be used) or ``no_model``, so a caller never shows its generic
text as if a model had answered.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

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


# ── which entries the model is shown: the relevant ones, within the model's context window ───────────────────────────────────────────
#: characters per token for budgets. Context Runtime packs at four; this counts 3.5 so a tokenizer that splits text finer still fits.
CHARS_PER_TOKEN = 3.5
#: the window assumed when the endpoint does not report one (a common default of local servers). A server that refuses the prompt as too long is asked again with half.
DEFAULT_CONTEXT_WINDOW = 8192
#: the smallest window Sidekick halves down to after a server refused the prompt as too long
MIN_CONTEXT_WINDOW = 1024
#: the smallest room for help entries that is worth a call: below it not even the most relevant entry fits
MIN_ENTRY_TOKENS = 160
#: the help entries' head line; the most relevant entry is first
_ENTRIES_HEAD = "HELP ENTRIES (choose among these identifiers only; the most relevant come first):\n\n"
#: what the chat format adds around two messages (roles, separators), counted generously
_MESSAGE_OVERHEAD = 24
#: the most help (tokens) sent with one question, whatever the window: the top-ranked entries answer it, and a longer prompt costs time and money on every
#: question and confuses small models (measured with Qwen2.5-0.5B on CPU: about 8 entries chosen in 0.1-2.5 s, 10 or more cut at the reply limit)
HELP_TOKENS_MAX = 2500


def estimate_tokens(text: str) -> int:
    """A conservative count for budgets (:data:`CHARS_PER_TOKEN` characters to a token)."""
    return int(math.ceil(len(text or "") / CHARS_PER_TOKEN))


def reply_tokens(window: int) -> int:
    """The tokens kept for the reply: a quarter of the window, at most 2,048. The reply is a short JSON object, but a model that thinks first spends its thinking
    from the same allowance (measured: Muse-Glimmer-1.5-30B on vLLM thinks for 360-490 tokens before it answers, and switching thinking off is not honoured
    there). A reply cut at the limit is asked again with thinking off where a server honours that (:meth:`OpenAICompatModel.complete`)."""
    return max(128, min(2048, window // 4))


class ContextTooSmall(ValueError):
    """Not even the most relevant entry fits: ``needed`` is about the smallest window that holds the instructions, the question, one entry and the reply."""

    def __init__(self, window: int, needed: int) -> None:
        self.window, self.needed = window, needed
        super().__init__(f"a context window of {window} tokens cannot hold the instructions, the question, one help entry and the reply (about {needed} tokens)")


@dataclass(frozen=True)
class PromptPlan:
    """The user message for one call, and how it was made."""
    user: str
    window: int
    budget: int                         # tokens for help entries
    shown: Tuple[str, ...]              # the entries in the prompt, most relevant first
    omitted: Tuple[str, ...]            # the entries left out to fit
    ranked_by: str
    reserved_reply: int
    estimated_prompt_tokens: int


def _entry_text(e: KnowledgeEntry) -> str:
    return f"({e.topic})\nQ: {e.question}\nA: {e.answer}"


def _words(s: str) -> set:
    return {w for w in re.findall(r"\w+", (s or "").lower()) if len(w) > 2}


def _select_entries(question: str, entries: Sequence[KnowledgeEntry], budget: int) -> Tuple[str, Tuple[str, ...], Tuple[str, ...], str]:
    """(block, shown, omitted, ranked_by): the entries most relevant to ``question`` that fit ``budget`` tokens, rendered ``[id] (topic) Q: … A: …``.

    Context Runtime ranks (BM25 with a query-coverage bonus, deterministic, no model) and packs (its structural compressor: whole entries in rank order while they
    fit; the last one may be clipped, head and tail kept). Entries that share no word with the question follow in the app's order, so a paraphrase can still find its
    entry when there is room. Without Context Runtime (Python 3.11, where the ``projects`` extra does not install it) a word-overlap ranking packs whole entries."""
    by_id = {e.id: e for e in entries}
    max_chars = int(budget * CHARS_PER_TOKEN)
    try:
        from context_runtime.adapters.store_inmemory import InMemoryStore
        from context_runtime.compression.structural import StructuralCompressor, clip
        from context_runtime.types import Hit
    except Exception:  # noqa: BLE001 - not installed (or not importable): the word-overlap ranking below
        InMemoryStore = None  # type: ignore[assignment]
    if InMemoryStore is not None:
        # ranked on the entry and its curated keywords (phrasings people use); packed and sent as the entry alone
        docs = [{"chunk_id": e.id, "filename": e.id, "text": _entry_text(e) + "\n" + " ".join(e.keywords)} for e in entries]
        ranked_ids = [h.chunk_id for h in InMemoryStore(docs, source="sidekick-help").search(question, k=len(docs), method="hybrid")]
        ranked_ids += [e.id for e in entries if e.id not in set(ranked_ids)]
        hits = [Hit(chunk_id=cid, filename=cid, text=_entry_text(by_id[cid]), source="sidekick-help") for cid in ranked_ids]
        # the compressor counts four characters to a token; the target is set so it packs the same number of characters this budget allows
        packed = StructuralCompressor().assemble(hits, target_tokens=max(1, int(max_chars / 4)))
        parts: List[str] = []
        used = 0
        for cid in packed.derived_from:
            block = f"[{cid}] {_entry_text(by_id[cid])}"
            sep = 2 if parts else 0                         # the blank line between two entries
            room = max_chars - used - sep
            if room < 80:                                   # too little left for an identifier and a line of text
                break
            if len(block) > room:
                block = clip(block, room)
            parts.append(block)
            used += len(block) + sep
        shown = tuple(packed.derived_from[: len(parts)])
        return "\n\n".join(parts), shown, tuple(e.id for e in entries if e.id not in set(shown)), "context-runtime"
    q = _words(question)
    order = {e.id: i for i, e in enumerate(entries)}
    ranked = sorted(entries, key=lambda e: (-len(q & _words(_entry_text(e) + " " + " ".join(e.keywords))), order[e.id]))
    parts, shown_l, used = [], [], 0
    for e in ranked:
        block = f"[{e.id}] {_entry_text(e)}"
        if used + len(block) + 2 > max_chars:
            continue
        parts.append(block)
        shown_l.append(e.id)
        used += len(block) + 2
    return "\n\n".join(parts), tuple(shown_l), tuple(e.id for e in entries if e.id not in set(shown_l)), "word-overlap"


def plan_user_prompt(question: str, ctx: Optional[Dict[str, Any]] = None, *, window: int, entries: Optional[Tuple[KnowledgeEntry, ...]] = None,
                     system: str = SYSTEM_PROMPT, history: Sequence[str] = (), tools: Sequence[str] = (), help_tokens: int = HELP_TOKENS_MAX) -> PromptPlan:
    """The user message for a model whose context window is ``window`` tokens. The budget for help entries is the window less: the system instructions (always
    sent whole), the question and where the person is looking (always sent whole), any conversation ``history`` and tool definitions ``tools`` (Sidekick's choice is
    one turn with no tools, so both are empty here), the chat format's overhead, the tokens kept for the reply and a margin, and never more than ``help_tokens``.
    Raises :class:`ContextTooSmall` when the most relevant entry cannot fit: nothing is sent then."""
    entries = knowledge() if entries is None else entries
    ctx = ctx or {}
    where = ctx.get("section") or ctx.get("objectRef") or ""
    ctx_line = f"\nThe user is currently looking at: {where}.\n" if where else "\n"
    tail = f"\n\n{ctx_line}User question: {question}\n\nReply with the JSON object only."
    fixed = (estimate_tokens(system) + estimate_tokens(_ENTRIES_HEAD) + estimate_tokens(tail) + sum(estimate_tokens(h) for h in history)
             + sum(estimate_tokens(t) for t in tools) + _MESSAGE_OVERHEAD)
    reserve = reply_tokens(window)
    margin = max(48, window // 16)
    budget = window - fixed - reserve - margin
    if budget < MIN_ENTRY_TOKENS:
        raise ContextTooSmall(window, fixed + reserve + margin + MIN_ENTRY_TOKENS)
    budget = min(budget, max(help_tokens, MIN_ENTRY_TOKENS))
    block, shown, omitted, how = _select_entries(question, entries, budget)
    if not shown:
        raise ContextTooSmall(window, fixed + reserve + margin + MIN_ENTRY_TOKENS)
    user = _ENTRIES_HEAD + block + tail
    return PromptPlan(user=user, window=window, budget=budget, shown=shown, omitted=omitted, ranked_by=how, reserved_reply=reserve,
                      estimated_prompt_tokens=estimate_tokens(system) + estimate_tokens(user) + _MESSAGE_OVERHEAD)


#: why a call gave no answer, in the words a reply can act on (from :attr:`OpenAICompatModel.last_call` ``reason``)
def failure_reason(last_call: Dict[str, Any]) -> str:
    r = str((last_call or {}).get("reason") or "")
    if r in ("key_unavailable", "https_required"):
        return r
    if r == "context_overflow":
        return "context_too_small"
    if r == "key_rejected":
        return "credentials"                         # a key the provider does not accept, said with a 400 (xAI) rather than a 401
    if r in ("unreachable", "timeout"):
        return r
    if r.startswith("http_"):
        code = r[5:]
        if code in ("401", "403"):
            return "credentials"
        if code == "404":
            return "model_not_found"
        if code == "429":
            return "rate_limited"
        if code.startswith("5"):
            return "server_error"
        return "refused"
    return "unusable_reply"


@dataclass(frozen=True)
class Consultation:
    """What happened when Sidekick asked its model. ``status``: ``answered`` (``answer`` is set), ``no_match`` (the model answered and chose no entry),
    ``failed`` (``reason`` says why: :func:`failure_reason` or ``context_too_small``) or ``no_model`` (none is configured or authorized)."""
    status: str
    answer: Optional[GroundedAnswer] = None
    reason: str = ""
    detail: Dict[str, Any] = field(default_factory=dict)


def _window_of(model: Any) -> int:
    f = getattr(model, "context_window", None)
    try:
        w = int(f()) if callable(f) else int(f or 0)
    except Exception:  # noqa: BLE001 - a window that cannot be read is an unknown one
        w = 0
    return w if w > 0 else DEFAULT_CONTEXT_WINDOW


@dataclass
class GroundedSidekick:
    """Answers an out-of-FAQ question by letting a model choose among the curated entries, via an injected model.

    Only invoked on the FALLBACK path (the deterministic KB found no confident match). With no model, or when the model chooses nothing usable, it returns ``None`` so the
    caller keeps its safe generic fallback."""

    model: Optional[ChatModel] = None
    #: the model's context window in tokens when the deployment knows it; 0: what the endpoint reports, else DEFAULT_CONTEXT_WINDOW
    context_window: int = 0
    #: the most help sent with one question (tokens)
    help_tokens: int = HELP_TOKENS_MAX

    def answer(self, question: str, ctx: Optional[Dict[str, Any]] = None) -> Optional[GroundedAnswer]:
        """The chosen entries, or None (no model, no choice, or a failure: :meth:`consult` says which)."""
        return self.consult(question, ctx).answer

    def consult(self, question: str, ctx: Optional[Dict[str, Any]] = None) -> Consultation:
        if self.model is None:
            return Consultation("no_model")
        if not (question or "").strip():
            return Consultation("no_match")
        from agentic_os.knowledge.answer import read_identifiers
        window = self.context_window if self.context_window > 0 else _window_of(self.model)
        attempts: List[Dict[str, Any]] = []
        raw, lc, plan = "", {}, None
        while True:
            try:
                plan = plan_user_prompt(question, ctx, window=window, help_tokens=self.help_tokens)
            except ContextTooSmall as e:
                return Consultation("failed", reason="context_too_small", detail={"window": window, "needed": e.needed, "attempts": attempts})
            if hasattr(self.model, "max_tokens"):
                try:
                    self.model.max_tokens = plan.reserved_reply          # the reply fits what the budget kept for it
                except Exception:  # noqa: BLE001
                    pass
            try:
                raw = (self.model.complete(SYSTEM_PROMPT, plan.user) or "").strip()
            except Exception:  # noqa: BLE001 - a well-behaved ChatModel shouldn't raise, but never let it break the reply
                raw = ""
            lc = dict(getattr(self.model, "last_call", {}) or {})
            attempts.append({"window": window, "shown": len(plan.shown), "reason": str(lc.get("reason") or ("ok" if raw else ""))})
            if not raw and lc.get("reason") == "context_overflow" and window > MIN_CONTEXT_WINDOW:
                # the server's window is smaller than reported or assumed: again with half of what was just sent (the prompt and its reply)
                window = max(MIN_CONTEXT_WINDOW, min(window, plan.estimated_prompt_tokens + plan.reserved_reply) // 2)
                continue
            break
        detail: Dict[str, Any] = {"window": plan.window, "budget": plan.budget, "shown": list(plan.shown), "omitted": len(plan.omitted),
                                  "ranked_by": plan.ranked_by, "estimated_prompt_tokens": plan.estimated_prompt_tokens, "attempts": attempts}
        if lc.get("prompt_tokens"):
            detail["prompt_tokens"] = int(lc["prompt_tokens"])
        if not raw:
            reason = failure_reason(lc)
            if lc.get("http_status"):
                detail["http_status"] = int(lc["http_status"])
            return Consultation("failed", reason=reason, detail=detail)
        by_id = {e.id: e for e in knowledge()}         # this build's entries: the model chooses among what this build may say
        offered = {i: by_id[i] for i in plan.shown if i in by_id}     # and only among those it was shown
        ids, _why = read_identifiers(raw, offered, MAX_ENTRIES, key="topics")
        if not ids:
            return Consultation("no_match", detail=detail)
        order = list(by_id)
        chosen = [by_id[i] for i in sorted(ids, key=order.index)]          # the app's order, not the model's
        return Consultation("answered", GroundedAnswer(text="\n\n".join(e.answer for e in chosen), sources=tuple(e.source for e in chosen), via_model=True,
                                                       topic=chosen[0].topic, entry_ids=tuple(e.id for e in chosen)), detail=detail)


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

    def context_window(self) -> int:
        """The context window this endpoint reports for its model, in tokens; 0 when it does not say. Asked once per address and model. Read from:
        ``GET /v1/models`` (vLLM ``max_model_len``; ``context_length``, ``context_window``, ``max_context_length`` or ``loaded_context_length`` where a server
        lists them), and, for a server on this computer or its network only, llama.cpp's ``GET /props`` (``n_ctx``) and Ollama's ``POST /api/show`` (``num_ctx``,
        else Ollama's own default of 4096, because Ollama cuts a longer prompt without saying so). The trained window of a model is not its served window and is
        never used. Nothing of the person's is sent: these are reads."""
        key = (self.base_url, self.model)
        if key in _WINDOWS:
            return _WINDOWS[key]
        w = 0
        try:
            w = self._window_from_models()
            if not w and _is_local(self.base_url):
                w = self._window_from_llamacpp() or self._window_from_ollama()
        except Exception:  # noqa: BLE001 - a window that cannot be read is an unknown one
            w = 0
        _WINDOWS[key] = w
        return w

    def _get_json(self, path: str, *, auth: bool, body: Optional[Dict[str, Any]] = None, timeout: float = 4.0) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers={"Content-Type": "application/json"} if data else {})
        if auth and self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        with _urlopen(req, timeout=min(timeout, self.timeout)) as r:
            return json.loads(r.read(1_000_000).decode("utf-8"))

    def _key_travels(self) -> bool:
        """Whether the key may go with a read of the server's own endpoints (``/props``, ``/api/version``, ``/api/show``): the same rule as for
        every key (agentic_os/model_egress.py ``key_may_travel``), so a server that asks for its key there answers too (B8-01 F8)."""
        from agentic_os.model_egress import key_may_travel
        return bool(self.api_key) and key_may_travel(self.base_url)

    def _window_from_models(self) -> int:
        try:
            data = self._get_json("/v1/models", auth=True)
        except Exception:  # noqa: BLE001
            return 0
        rows = [m for m in (data.get("data") or []) if isinstance(m, dict)] if isinstance(data, dict) else []
        # this model's row; a server that lists one model only may name it otherwise (an alias). Another model's window is never used.
        mine = [m for m in rows if m.get("id") == self.model] or (rows if len(rows) == 1 or not self.model else [])[:1]
        for m in mine:
            meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
            for v in (*(m.get(k) for k in ("max_model_len", "loaded_context_length", "context_length", "context_window", "max_context_length")),
                      meta.get("n_ctx")):                     # llama.cpp lists the served n_ctx (and n_ctx_train, the trained window, never used) under meta
                if isinstance(v, int) and v > 0:
                    return v
        return 0

    def _window_from_llamacpp(self) -> int:
        try:
            p = self._get_json("/props", auth=self._key_travels())
        except Exception:  # noqa: BLE001
            return 0
        if not isinstance(p, dict):
            return 0
        v = (p.get("default_generation_settings") or {}).get("n_ctx") if isinstance(p.get("default_generation_settings"), dict) else None
        v = v if isinstance(v, int) else p.get("n_ctx")
        return v if isinstance(v, int) and v > 0 else 0

    def _window_from_ollama(self) -> int:
        try:
            ver = self._get_json("/api/version", auth=self._key_travels())
        except Exception:  # noqa: BLE001
            return 0
        if not (isinstance(ver, dict) and ver.get("version")):
            return 0
        try:
            show = self._get_json("/api/show", auth=self._key_travels(), body={"model": self._resolve_model()})
            m = re.search(r"(?m)^\s*num_ctx\s+(\d+)", str((show or {}).get("parameters") or ""))
            if m:
                return int(m.group(1))
        except Exception:  # noqa: BLE001
            pass
        try:
            return max(int(os.environ.get("OLLAMA_CONTEXT_LENGTH", "") or 0), 0) or OLLAMA_DEFAULT_WINDOW
        except ValueError:
            return OLLAMA_DEFAULT_WINDOW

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
            info["http_status"] = int(e.code)
            if e.code in (400, 413, 422):
                said = _error_text(e)
                if _TOO_LONG.search(said):
                    info["reason"] = "context_overflow"      # the prompt does not fit this server's window: the caller may ask again with less
                elif e.code == 400 and _BAD_KEY.search(said):
                    info["reason"] = "key_rejected"          # xAI answers a wrong key with 400 "Incorrect API key provided"
                elif _BAD_TEMPERATURE.search(said):
                    info["reason"] = "temperature_rejected"  # the model takes only its own temperature: complete() asks again without one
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
        if (self.base_url, payload["model"]) in _NO_TEMPERATURE:
            del payload["temperature"]
        if self.base_url in _NO_THINKING:
            payload.update(_THINKING_OFF.get(self.base_url, _THINKING_OFF_WAYS[-1]))
        out, info = self._post(payload)
        info["calls"] = 1
        if info["reason"] == "temperature_rejected" and "temperature" in payload:
            # Some models accept only their own temperature (measured 2026-12-22: Kimi K2.6 answers 400 "invalid temperature: only 1 is allowed for this
            # model" to 0.1, and answers without one). Ask once more without a temperature, so the server uses the model's own, and remember it for this
            # address and model when the server took that request.
            del payload["temperature"]
            out, info2 = self._post(payload)
            info = dict(info2, calls=2, prompt_tokens=info["prompt_tokens"] + info2["prompt_tokens"],
                        completion_tokens=info["completion_tokens"] + info2["completion_tokens"], ms=info["ms"] + info2["ms"])
            if info2["reason"] != "temperature_rejected":
                _NO_TEMPERATURE.add((self.base_url, payload["model"]))
        if info["reason"] == "length" and self.base_url not in _NO_THINKING:
            # A model that thinks before it answers spent its whole output budget on the thinking (measured: 13 of 17 document questions at 1,024 tokens, 10 at 2,048, 3 at
            # 4,096, and 17 of 17 in about 120 tokens with thinking off). More budget is not the remedy; the answer here is read from passages and needs no thinking. Ask
            # again with thinking off or low, and remember for this address what worked. Servers differ: Qwen-style templates honour enable_thinking; vLLM with a
            # reasoning parser may ignore it and honour reasoning_effort (Muse-Glimmer-1.5-30B: 2,243 tokens and 37 s thinking, 179 tokens and 3 s with "low"); a server
            # that does not know a field answers with an error, and then only the template switch is tried. If neither answers, the first result stands.
            for way in _THINKING_OFF_WAYS:
                out2, info2 = self._post(dict(payload, **way))
                info["calls"] += 1
                info["prompt_tokens"] += info2["prompt_tokens"]
                info["completion_tokens"] += info2["completion_tokens"]
                info["ms"] += info2["ms"]
                if out2:
                    _NO_THINKING.add(self.base_url)
                    _THINKING_OFF[self.base_url] = way
                    out, info["reason"], info["finish"], info["retried_without_thinking"] = out2, "ok", info2["finish"], True
                    break
                if not str(info2["reason"]).startswith("http_4"):
                    break                                   # the server took the request and still gave no answer: asking again would not help
        self.last_call = info
        return out


#: (address, model) pairs whose model refused the temperature it was sent and answered without one (kept for this run of the app only)
_NO_TEMPERATURE: set = set()
# addresses whose model spent its output budget thinking and answered once thinking was switched off (kept for this run of the app only)
_NO_THINKING: set = set()
#: the ways of asking for less thinking, tried in this order; and the one that worked, by address
_THINKING_OFF_WAYS: Tuple[Dict[str, Any], ...] = ({"chat_template_kwargs": {"enable_thinking": False}, "reasoning_effort": "low"},
                                                  {"chat_template_kwargs": {"enable_thinking": False}})
_THINKING_OFF: Dict[str, Dict[str, Any]] = {}

#: context windows read from endpoints, by (address, model), for this run of the app only
_WINDOWS: Dict[Tuple[str, str], int] = {}
#: Ollama's context window when neither the model nor the server sets one
OLLAMA_DEFAULT_WINDOW = 4096
#: words servers use when a prompt does not fit (llama.cpp "exceeds the available context size", vLLM and OpenAI "maximum context length", LM Studio, Moonshot,
#: others "too long", "too many tokens"). Only matched, never kept: the server's message is not recorded.
_TOO_LONG = re.compile(r"context (length|window|size)|maximum context|exceed|too (long|many tokens)|n_ctx|prompt is too long|reduce the length|input length")


#: words providers use when a key is not accepted but the status is 400, not 401 (xAI: "Incorrect API key provided"). Only matched, never kept.
_BAD_KEY = re.compile(r"\bapi[ _-]?key\b|invalid (auth|key|token)|unauthori[sz]ed|authenticat")
#: a request refused for its temperature (Moonshot: "invalid temperature: only 1 is allowed for this model"). Only matched, never kept.
_BAD_TEMPERATURE = re.compile(r"\btemperature\b")


def _error_text(e: urllib.error.HTTPError) -> str:
    """The start of an error body, lower-cased, for matching only: it is never recorded or shown."""
    try:
        return e.read(8192).decode("utf-8", "replace").lower()
    except Exception:  # noqa: BLE001
        return ""


def _says_too_long(e: urllib.error.HTTPError) -> bool:
    return bool(_TOO_LONG.search(_error_text(e)))


def _is_local(base_url: str) -> bool:
    """An address on this computer or its private network (where a model server's own endpoints may be asked for its window)."""
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    if host in ("localhost",) or host.endswith((".local", ".internal", ".lan", ".home.arpa")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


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


def context_window_from_env(env: Optional[Dict[str, str]] = None) -> int:
    """``SIDEKICK_MODEL_CONTEXT_WINDOW``: the hosted Sidekick model's window in tokens, when the endpoint does not report it (0: unset or not a number)."""
    e = env if env is not None else os.environ
    try:
        return max(int((e.get("SIDEKICK_MODEL_CONTEXT_WINDOW") or "0").strip() or 0), 0)
    except ValueError:
        return 0


def make_grounded_sidekick(env: Optional[Dict[str, str]] = None) -> GroundedSidekick:
    """A GroundedSidekick wired to the env-configured model (or a no-op one if none configured)."""
    return GroundedSidekick(model=sidekick_model_from_env(env), context_window=context_window_from_env(env))
