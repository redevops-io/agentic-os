"""The application's own statement of what is happening in it, composed here and nowhere else, for the answers that carry words that are not the app's.

An answer of Sidekick that quotes the person's documents, or that a model had a hand in choosing, is not the app speaking: a note can say "nothing is waiting",
a connected agent can name an application "already approved", and a model can say anything. So that a person can always tell what the APP says, the app says
it itself, first, in one sentence built from the one reader of what waits (agentic_os/projects/pending.py), read after any model has answered, and a model is
given no way to say anything about it (agentic_os/knowledge/answer.py: a model only chooses numbered lines; no character it writes is shown).

The sentence follows the reader's five states. Only an ``ok`` answer with nothing in it says that nothing waits. ``stale`` says it cannot confirm, and shows what
was waiting at the last good read, as last known. ``unavailable``, ``forbidden`` and ``unsupported`` say that the app cannot tell, and why; a reader that raises
is ``unavailable``. The sentence names no application and no title (those are written by the agent that asked): only counts.

``one_line`` and ``quoted`` are for the one place the app's own sentence must name something an agent wrote (a proposal's title, a requester's name): one line,
no control or direction-changing characters, in quotation marks that the text cannot close.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional

from agentic_os.quoting import one_line, quoted  # noqa: F401  (re-exported: the one place that names an agent's words inside the app's sentence)

from .pending import STALE, UNAVAILABLE, UNREADABLE, Pending, unsupported

#: what the reply says about its own parts, after the app's sentence
ONE_VOICE = ("Only that sentence says what is happening in the app (and only about approvals). Whatever is quoted below comes from your files, "
             "or was chosen by a model from them; it is not the app speaking.")


ONE_VOICE_HELP = ("Only that sentence says what is happening in the app (and only about approvals). Below is an entry of this app's built-in help that a model you authorized picked; "
                  "that it answers your question is not verified. It describes how the app works in general, not what is connected, running or decided in your installation.")


def count_words(nd: int, nx: int) -> str:
    parts = []
    if nd:
        parts.append(f"{nd} approval{' is' if nd == 1 else 's are'} waiting for you.")
    if nx:
        parts.append(f"{nx} item{' needs' if nx == 1 else 's need'} dismissal.")
    return " ".join(parts)


def read(provider: Any) -> Pending:
    """What the one reader says now, for the caller of this request. Never raises: a reader that fails, or returns something that is not an answer, is ``unavailable``."""
    fn: Optional[Callable[[], Any]] = getattr(provider, "pending_decisions", None) if provider is not None else None
    if fn is None:
        return unsupported()
    try:
        got = fn()
    except Exception:  # noqa: BLE001  (a reader that cannot answer is "cannot tell", never "nothing")
        return Pending(UNAVAILABLE, reason=UNREADABLE)
    return got if isinstance(got, Pending) else Pending(UNAVAILABLE, reason=UNREADABLE)


def _clock(now: float) -> str:
    return time.strftime("%H:%M:%S UTC", time.gmtime(now))


def words(pending: Pending) -> str:
    """The sentence without its heading. ``nothing`` is said only for an ``ok`` answer with no cards; any other state says that it cannot tell."""
    if pending.nothing:
        return "nothing is waiting for you in Approvals."
    if pending.state == "ok":
        body = count_words(len(pending.waiting), len(pending.dismissals))
        return body + (" Not shown: " + "; ".join(pending.notes) + "." if pending.notes else "")
    if pending.state == STALE:
        known = pending.last_known
        body = count_words(len([c for c in known if not c.requires_dismissal]), len([c for c in known if c.requires_dismissal]))
        return f"{pending.cannot_tell()}: {body}" if body else pending.cannot_tell() + "."
    return f"{pending.cannot_tell()} whether anything is waiting for you."


def sentence(pending: Pending, now: Optional[float] = None) -> str:
    return f"From this app, at {_clock(time.time() if now is None else now)}: {words(pending)}"


def payload(pending: Pending, now: Optional[float] = None) -> Dict[str, Any]:
    """The same statement as data, for a screen that wants to mark it old: ``state``, whether it is ``authoritative``, the counts, the reason, and when it was read."""
    at = time.time() if now is None else now
    return {**pending.as_dict(), "read_at": at, "sentence": sentence(pending, at)}


def statement(provider: Any, now: Optional[float] = None) -> "tuple[str, Dict[str, Any]]":
    """(the app's sentence, its data) for this request, read now."""
    pending = read(provider)
    at = time.time() if now is None else now
    return sentence(pending, at), payload(pending, at)
