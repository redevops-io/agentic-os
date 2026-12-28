"""What waits for the person: ONE reader, and one typed answer, for every surface that says so.

The Approvals badge and list, Today's headline and feed, Sidekick's "what needs me?" and the Attention view all answer the same question,
"is something waiting for me to decide?". They used to answer it separately: the approval list read the approval center, and the others
read the registered producers and never looked at it, so the app could show one waiting card and say, in the same minute, that nothing
needed the person. This module is the only place that asks the approval center, and the only place that counts what it returns.

The answer is a :class:`Pending` with one of five states, so that "nothing" can only ever mean nothing:

* ``ok``          the center answered. ``cards`` may be empty (nothing waits: the only state in which anyone may say so) or not.
* ``unavailable`` it could not be read, or a product that holds approvals did not answer. Nobody knows. ``reason`` says why.
* ``stale``       it could not be read now; ``last_known`` is what the last good read of THIS person's session showed, at ``as_of``.
* ``forbidden``   the caller is not the person these approvals belong to. They are not counted for, or shown to, anyone else.
* ``unsupported`` this deployment has no pending reader, or a hosted one cannot name the caller: nobody has looked, so nothing can be said.

The type has no way to read a list out of a state that is not an answer: ``cards``, ``waiting``, ``dismissals``, ``recent`` and ``count`` raise
:class:`NotAnswered` unless the state is ``ok``, and ``last_known`` exists only for ``stale``. A consumer says "nothing needs you" for
``ok`` with no cards (``nothing``) and "I cannot tell right now (reason)" for the rest (``cannot_tell()``). tests/test_pending_consumers.py
checks, by reading the source, that no consumer touches those attributes in a function that does not look at the state.

A proposal whose agent was disconnected cannot be approved by anyone: the center offers reject only. Those cards carry
``requires_dismissal`` and are listed apart (``dismissals``) from the ones that can still be decided (``waiting``).

The last good read is kept per session and per authorization epoch (``epoch``: what the person's connected agents and their grants were).
It is dropped when the session ends, when the epoch changes (an agent is revoked or its grants change), and it is never shown to another
session or principal.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from .approval_center import ApprovalCenter, Card, Person

OK, UNAVAILABLE, STALE, FORBIDDEN, UNSUPPORTED = "ok", "unavailable", "stale", "forbidden", "unsupported"
_LOG = logging.getLogger("agentic_os.projects.pending")
NOT_THE_PERSON = "approvals are shown only to the person at the app"
UNREADABLE = "the approvals could not be read"
UNUSABLE = "the approval records are damaged or cannot be used"
NO_READER = "no pending reader for this deployment"


class NotAnswered(Exception):
    """A list was asked of a state that is not an answer. Say that it cannot be told, not that it is empty."""

    def __init__(self, state: str, reason: str) -> None:
        super().__init__(f"the pending state is {state} ({reason}): there is no list to read")
        self.state, self.reason = state, reason


@dataclass(frozen=True)
class Pending:
    state: str
    held: Tuple[Card, ...] = ()             # what the center returned (``stale``: what it returned at ``as_of``). Read it only through the properties.
    held_recent: Tuple[Card, ...] = ()      # what was decided lately, for the Approvals screen
    reason: str = ""                        # why the state is not ``ok``
    as_of: Optional[float] = None           # ``stale`` only: when ``last_known`` was read
    notes: Tuple[str, ...] = ()             # ``ok`` with cards, but a product that holds approvals did not answer: what is not shown

    def _answered(self) -> None:
        if self.state != OK:
            raise NotAnswered(self.state, self.reason)

    @property
    def cards(self) -> Tuple[Card, ...]:
        """Everything that waits for the person (decidable or to dismiss). Only an ``ok`` answer has them."""
        self._answered()
        return self.held

    @property
    def waiting(self) -> Tuple[Card, ...]:
        """What can still be approved or rejected."""
        self._answered()
        return tuple(c for c in self.held if not c.requires_dismissal)

    @property
    def dismissals(self) -> Tuple[Card, ...]:
        """What can only be rejected, because its agent was disconnected (or its authority ended)."""
        self._answered()
        return tuple(c for c in self.held if c.requires_dismissal)

    @property
    def recent(self) -> Tuple[Card, ...]:
        self._answered()
        return self.held_recent

    @property
    def count(self) -> int:
        self._answered()
        return len(self.held)

    @property
    def last_known(self) -> Tuple[Card, ...]:
        """What the last good read showed: a ``stale`` answer only, and never to be counted as what waits now."""
        if self.state != STALE:
            raise NotAnswered(self.state, self.reason)
        return self.held

    @property
    def nothing(self) -> bool:
        """True only when the center answered and nothing waits. The one case in which "nothing needs you" is a true sentence."""
        return self.state == OK and not self.held

    @property
    def answered(self) -> bool:
        return self.state == OK

    def cannot_tell(self) -> str:
        """The plain sentence for a state that is not an answer; empty for an ``ok`` that carries one."""
        if self.state == OK:
            return ""
        if self.state == STALE:
            when = time.strftime("%H:%M UTC", time.gmtime(self.as_of or 0))
            return f"I cannot confirm right now ({self.reason}); this is what was waiting at {when}"
        if self.state == UNSUPPORTED:
            return f"I cannot tell here ({self.reason})"
        return f"I cannot tell right now ({self.reason})"

    def as_dict(self) -> Dict[str, Any]:
        """For the payloads. ``count`` is a number only when it is an answer (``stale``: the last known number, flagged ``authoritative: false``)."""
        n: Optional[int] = len(self.held) if self.state in (OK, STALE) else None
        return {"state": self.state, "count": n, "authoritative": self.state == OK, "reason": self.reason, "as_of": self.as_of,
                "notes": list(self.notes), "cannot_tell": self.cannot_tell(),
                "dismissals": len([c for c in self.held if c.requires_dismissal]) if self.state in (OK, STALE) else None}


def unsupported(reason: str = NO_READER) -> Pending:
    """What a deployment with no pending reader answers (or one that cannot name the caller): nobody has looked, so nobody can say
    that nothing waits."""
    return Pending(UNSUPPORTED, reason=reason)


class PendingDecisions:
    """The single reader of the approval center for the person at the app."""

    def __init__(self, center: ApprovalCenter, *, clock: Callable[[], float] = time.time, epoch: Callable[[], str] = lambda: "",
                 health: Callable[[], str] = lambda: "", keep: bool = True) -> None:
        self.center, self.clock, self.epoch = center, clock, epoch
        self.health = health        # "" while the approval records are usable, else why not: a list read from a bad record is not an answer
        self.keep = keep            # False where a caller has no session to keep a last good read for: such a reader never answers ``stale``
        self._lock = threading.Lock()
        # the last read that had no problem, per (person, session): (session, epoch, when, cards). The session object is held so a
        # reused ``id`` can never be mistaken for it.
        self._last: Dict[Tuple[str, int], Tuple[Any, str, float, Tuple[Card, ...]]] = {}

    def read(self, person: Optional[Person], *, recent: int = 0, session: Any = None) -> Pending:
        if person is None:
            return Pending(FORBIDDEN, reason=NOT_THE_PERSON)
        try:
            now_epoch = self.epoch()
        except Exception:  # noqa: BLE001  (an authorization state that cannot be read is a change: keep nothing from before)
            now_epoch = "?" + str(time.time())
        try:
            wrong = self.health()
        except Exception as e:  # noqa: BLE001  (a check that cannot be made is a record that cannot be trusted)
            _LOG.warning("the approval records could not be checked: %s", type(e).__name__)
            return self._lapse(person, session, now_epoch, UNREADABLE)
        if wrong:
            _LOG.warning("the approval records cannot be used: %s", wrong)
            return self._lapse(person, session, now_epoch, f"{UNUSABLE}: {wrong}")
        try:
            listing = self.center.listing(person, recent=recent)
        except Exception as e:  # noqa: BLE001  (a store that cannot be read is "unknown", never "empty")
            _LOG.warning("the approval center could not be read: %s", type(e).__name__)
            return self._lapse(person, session, now_epoch, UNREADABLE)
        cards, problems = tuple(listing["waiting"]), tuple(str(p) for p in listing["problems"])
        done = tuple(listing["recent"])
        if problems and not cards:
            return self._lapse(person, session, now_epoch, "; ".join(problems), done)
        if not problems and self.keep:
            with self._lock:
                self._last[(person.principal, id(session))] = (session, now_epoch, self.clock(), cards)
        return Pending(OK, cards, done, notes=problems)

    def forget(self, sessions: Any = None) -> None:
        """Drop what was kept for ``sessions`` (they ended), or for everyone."""
        with self._lock:
            if sessions is None:
                self._last.clear()
                return
            gone = {id(s) for s in sessions}
            for key in [k for k, v in self._last.items() if k[1] in gone or id(v[0]) in gone]:
                del self._last[key]

    def _lapse(self, person: Person, session: Any, epoch: str, reason: str, recent: Tuple[Card, ...] = ()) -> Pending:
        key = (person.principal, id(session))
        with self._lock:
            kept = self._last.get(key)
            if kept is not None and (kept[0] is not session or kept[1] != epoch):
                del self._last[key]                          # another session, or the authorization changed since: it is not this caller's to be shown
                kept = None
        if kept is not None and kept[3]:
            return Pending(STALE, kept[3], recent, reason=reason, as_of=kept[2])
        return Pending(UNAVAILABLE, (), recent, reason=reason)
