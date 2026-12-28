"""Conversation compaction — free context window space at a threshold, opt-in.

A reusable context-management utility for any session layer that carries an LLM conversation (Sidekick,
a chat runtime). Mirrors xai-grok-build's compaction policy: auto-compact at a % threshold, an optional
**memory flush** (pull the durable facts out *before* the history is summarized away), an optional
**two-pass** pass (speculatively summarize the prefix, then fold in the recent tail), and a
**wall-clock budget** — the backstop for a reasoning runaway that a token limit alone misses.

This is **opt-in and off by default** (``CompactionPolicy.enabled = False``) — nothing compacts
unless a caller turns it on. The summarizer is injected (``summarize(text) -> str``); the caller owns
*when* to call this — the utility never owns the loop.

A memory note or summary is the summarizer's words, so it is never given the system role. Trust labels
are the ones in :mod:`agentic_os.mission.context_integrity`, which also pins the owner's scope.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


@dataclass
class CompactionPolicy:
    """When + how a session compacts its conversation. Off by default."""
    enabled: bool = False                        # opt-in — per request, not a default behavior
    auto_compact_threshold_percent: int = 85     # compact when this % of the window is used
    compact_model: str | None = None             # model for the summary (None = the session's model)
    memory_flush_enabled: bool = False           # summarize durable facts before dropping history
    two_pass_enabled: bool = False               # speculative prefix summary (pass 1) + tail fold (pass 2)
    wall_clock_budget_secs: int = 300            # a summary generation over this is cut + retried
    keep_recent: int = 6                         # messages of the recent tail kept verbatim


def should_compact(used_tokens: int, window_tokens: int, policy: CompactionPolicy) -> bool:
    """True when usage crosses the policy threshold (and compaction is enabled)."""
    if not policy.enabled or window_tokens <= 0:
        return False
    return (used_tokens / window_tokens) * 100 >= policy.auto_compact_threshold_percent


def compact(messages: list[dict], policy: CompactionPolicy, summarize: Callable[[str], str],
            *, note1: str | None = None) -> list[dict]:
    """Compact a message list to free context → ``[<memory note?>, <history summary>, *recent_tail]``.

    ``summarize`` is the injected model call (the only capability this uses). ``note1`` is the
    optional pass-1 speculative summary of the prefix (from a background turn) — when two-pass is on
    and ``note1`` is supplied, pass 2 folds it in instead of re-summarizing from scratch. Returns the
    input unchanged when disabled or already short.

    The memory note and the summary are ``user`` messages labelled with the lowest trust of what went
    in (``note1`` carries no label, so folding it in gives the untrusted one). A message in the kept tail
    that is in the system role without an ``owner`` or ``system`` label is moved to ``user``.
    """
    if not policy.enabled or len(messages) <= policy.keep_recent:
        return messages
    # imported here because that module imports this one
    from .context_integrity import DERIVED_UNTRUSTED, _UNTRUSTED_FENCE, demote_untrusted_system_roles, summary_trust
    tail = messages[-policy.keep_recent:]
    prefix = messages[:-policy.keep_recent]
    prefix_text = "\n".join(f"{m.get('role', '')}: {m.get('content', '')}" for m in prefix)
    trust = summary_trust(prefix)

    def made(kind: str, label: str, text: str) -> dict:
        fence = _UNTRUSTED_FENCE if label == DERIVED_UNTRUSTED else ""
        return {"role": "user", "content": fence + text, "prov": {"trust": label, "source": "compaction", "id": kind}}

    out: list[dict] = []
    if policy.memory_flush_enabled:
        out.append(made("memory", trust, "MEMORY (kept across compaction):\n" + summarize(
            "Extract the durable facts, decisions, and open threads worth keeping:\n" + prefix_text)))
    if policy.two_pass_enabled and note1:
        summary = summarize(f"Fold this running summary into a final one:\n{note1}\n\nRecent prefix:\n{prefix_text}")
        trust = DERIVED_UNTRUSTED
    else:
        summary = summarize("Summarize this conversation so it can be dropped from context:\n" + prefix_text)
    out.append(made("summary", trust, "SUMMARY of earlier conversation:\n" + summary))
    return out + demote_untrusted_system_roles(tail)
