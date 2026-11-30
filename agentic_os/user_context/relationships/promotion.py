"""The only way a learned observation can become anything with authority, and the three ways it never can.

A learned observation (kind ``learned``, category ``runtime_learning``) is a low-authority hint. Nothing in the app turns one into

* a **constraint or preference** (an entry in Your context, which does change what is proposed),
* a **grant** (authority for an agent or a workflow), or
* a **fact** (evidence about the person's applications or documents)

by itself: no recorder, reader, planner or sweep calls anything here. A person may choose to write a context entry because of what they saw in an observation; that is
``promote_observation`` with an explicit confirmation, which writes an ordinary entry AS THAT PERSON (source ``user``, with their own key and value: nothing is copied from the
observation) and records who, when, which observation and why, in both audits. Promotion to a grant or to a fact is refused, always: a grant is given on the agent's screen,
and a fact has to come from a record or a document with its evidence.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from agentic_os.user_context.model import ContextError

REFUSED = {
    "grant": "A grant is given only by you, on the agent's screen. An observation the app inferred can never become one.",
    "fact": "A fact has to come from your application's own record or from a document with its evidence. An inferred observation can never become one.",
}
TARGET_KIND = {"constraint": "rule", "preference": "preference"}


class _Promotion:
    def promote_observation(self, edge_id: str, *, to: str, person: str, confirm: Any, reason: str, entry: Optional[Dict[str, Any]], store: Any,
                            on_entry: Optional[Callable[[Any], Any]] = None) -> Dict[str, Any]:
        if to not in ("constraint", "preference", "grant", "fact"):
            raise ContextError("bad_request", "to is constraint, preference, grant or fact.")
        item = self.explain_edge("runtime_learning", edge_id)                       # raises not_found for anything that is not a learned observation of this memory
        if to in REFUSED:
            self.audit("promotion_refused", person or "unknown", to=to, edge=edge_id[:24])
            raise ContextError("promotion_refused", REFUSED[to])
        if confirm is not True or not isinstance(person, str) or not person.strip():
            raise ContextError("promotion_refused", "Only you, with an explicit confirmation, can turn an observation into one of your own entries.")
        if not isinstance(reason, str) or len(reason.strip()) < 10:
            raise ContextError("reason_required", "Say why you are making this observation your own entry (at least 10 characters).")
        if not isinstance(entry, dict) or entry.get("kind") != TARGET_KIND[to] or entry.get("source", "user") != "user":
            raise ContextError("bad_request", f"To make a {to}, write the entry yourself: {{kind: '{TARGET_KIND[to]}', key, value}}. Nothing is copied from the observation.")
        e = store.add({k: v for k, v in entry.items() if k != "source"}, actor=person, source="user")
        self.audit("promote", person, to=to, edge=edge_id[:24], entry=e.id, reason_chars=len(reason.strip()))
        if on_entry is not None:
            try:
                on_entry(e)
            except Exception:                                                      # noqa: BLE001
                pass
        return {"promoted": True, "to": to, "entry": e.to_dict(), "by": person, "at": self._graph().format_ts(self._clock()), "observation": edge_id, "observation_authority": item["authority"],
                "note": "The observation itself is unchanged and still a hint; the entry is yours."}
