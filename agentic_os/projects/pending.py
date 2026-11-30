"""What waits for the person: ONE reader, and one typed answer, for every surface that says so.

The Approvals badge and list, Today's headline and feed, Sidekick's "what needs me?" and the Attention view all answer the same question,
"is something waiting for me to decide?". They used to answer it separately: the approval list read the approval center, and the others
read the registered producers and never looked at it, so the app could show one waiting card and say, in the same minute, that nothing
needed the person. This module is the only place that asks the approval center, and the only place that counts what it returns.

The answer is a :class:`Pending` with one of four states, so that "nothing" can only ever mean nothing:

* ``ok``          the center answered. ``cards`` may be empty (nothing waits: the only state in which anyone may say so) or not.
* ``unavailable`` it could not be read, or a product that holds approvals did not answer. Nobody knows. ``reason`` says why.
* ``stale``       it could not be read now; ``cards`` are what the last good read showed, at ``as_of``.
* ``forbidden``   the caller is not the person these approvals belong to. They are not counted for, or shown to, anyone else.

A consumer says "nothing needs you" for ``ok`` with no cards and says "I cannot tell right now (reason)" for the rest.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from .approval_center import ApprovalCenter, Card, Person

OK, UNAVAILABLE, STALE, FORBIDDEN = "ok", "unavailable", "stale", "forbidden"
_LOG = logging.getLogger("agentic_os.projects.pending")
NOT_THE_PERSON = "approvals are shown only to the person at the app"
UNREADABLE = "the approvals could not be read"


@dataclass(frozen=True)
class Pending:
    state: str
    cards: Tuple[Card, ...] = ()            # what waits (``stale``: what waited at ``as_of``)
    recent: Tuple[Card, ...] = ()           # what was decided lately, for the Approvals screen
    reason: str = ""                        # why the state is not ``ok``
    as_of: Optional[float] = None           # ``stale`` only: when ``cards`` was last read
    notes: Tuple[str, ...] = ()             # ``ok`` with cards, but a product that holds approvals did not answer: what is not shown

    @property
    def count(self) -> int:
        return len(self.cards)

    @property
    def nothing(self) -> bool:
        """True only when the center answered and nothing waits. The one case in which "nothing needs you" is a true sentence."""
        return self.state == OK and not self.cards

    def cannot_tell(self) -> str:
        """The plain sentence for a state that is not an answer; empty for an ``ok`` that carries one."""
        if self.state == OK:
            return ""
        if self.state == STALE:
            when = time.strftime("%H:%M UTC", time.gmtime(self.as_of or 0))
            return f"I cannot confirm right now ({self.reason}); this is what was waiting at {when}"
        return f"I cannot tell right now ({self.reason})"

    def as_dict(self) -> Dict[str, Any]:
        return {"state": self.state, "count": self.count, "reason": self.reason, "as_of": self.as_of, "notes": list(self.notes)}


class PendingDecisions:
    """The single reader of the approval center for the person at the app."""

    def __init__(self, center: ApprovalCenter, *, clock: Callable[[], float] = time.time) -> None:
        self.center, self.clock = center, clock
        self._lock = threading.Lock()
        self._last: Dict[str, Tuple[float, Tuple[Card, ...]]] = {}        # per person: the last read that had no problem

    def read(self, person: Optional[Person], *, recent: int = 0) -> Pending:
        if person is None:
            return Pending(FORBIDDEN, reason=NOT_THE_PERSON)
        try:
            listing = self.center.listing(person, recent=recent)
        except Exception as e:  # noqa: BLE001  (a store that cannot be read is "unknown", never "empty")
            _LOG.warning("the approval center could not be read: %s", type(e).__name__)
            return self._lapse(person, UNREADABLE)
        cards, problems = tuple(listing["waiting"]), tuple(str(p) for p in listing["problems"])
        done = tuple(listing["recent"])
        if problems and not cards:
            return self._lapse(person, "; ".join(problems), done)
        if not problems:
            with self._lock:
                self._last[person.principal] = (self.clock(), cards)
        return Pending(OK, cards, done, notes=problems)

    def _lapse(self, person: Person, reason: str, recent: Tuple[Card, ...] = ()) -> Pending:
        with self._lock:
            last = self._last.get(person.principal)
        if last is not None and last[1]:
            return Pending(STALE, last[1], recent, reason=reason, as_of=last[0])
        return Pending(UNAVAILABLE, (), recent, reason=reason)
