"""The application's own statement of what is happening in it, composed here and nowhere else, for the answers that carry words that are not the app's.

An answer of Sidekick that quotes the person's documents, or that a model had a hand in choosing, is not the app speaking: a note can say "nothing is waiting",
a connected agent can name an application "already approved", and a model can say anything. So that a person can always tell what the APP says, the app says
it itself, first, in one sentence built from the one reader of what waits (agentic_os/projects/pending.py), read after any model has answered, and a model is
given no way to say anything about it (agentic_os/knowledge/answer.py: a model only chooses numbered lines; no character it writes is shown).

The sentence follows the reader's five states. Only an ``ok`` answer with nothing in it says that nothing waits. ``stale`` says it cannot confirm, and shows what
was waiting at the last good read, as last known. ``unavailable``, ``forbidden`` and ``unsupported`` say that the app cannot tell, and why; a reader that raises
is ``unavailable``. The sentence names no application and no title (those are written by the agent that asked): only counts.

Where the app's own sentence has to name something an agent wrote (a proposal's title, a requester's name) it uses agentic_os/quoting.py: one line, no control or
direction-changing characters, in quotation marks that the text cannot close.
"""
from __future__ import annotations

import datetime as _dt
import re
import time
from typing import Any, Callable, Dict, Optional

from agentic_os import local_time

from .pending import STALE, UNAVAILABLE, UNREADABLE, Pending, unsupported

#: what the reply says about its own parts, after the app's sentence
ONE_VOICE = ("Only that sentence says what is happening in the app (and only about approvals). Whatever is quoted below comes from your files, "
             "or was chosen by a model from them; it is not the app speaking.")


ONE_VOICE_HELP = ("Only that sentence says what is happening in the app (and only about approvals). Below is an entry of this app's built-in help that a model you authorized picked; "
                  "that it answers your question is not verified. It describes how the app works in general, not what is connected, running or decided in your installation.")

#: The lead of a reply made of the app's built-in help that a model picked, when the question was not about what waits (so the app's sentence
#: about approvals, which would answer something nobody asked, is not added: audit NEW-2).
HELP_PICKED = ("From this app's built-in help: a model you authorized picked the entry below; that it answers your question is not verified. "
               "It describes how the app works in general, not what is connected, running or decided in your installation.")

#: Words of a question about what waits for the person (approvals, decisions, what needs them), in the languages the app is asked in. Such a
#: question gets the app's own sentence first, whatever else answers it; any other question about the app's help does not.
_ABOUT_STATE = re.compile(
    r"approv|pending|waiting|wait for|needs? me|need my|needs? you|decid|decision|queue|"
    r"genehmig|ausstehend|approuv|en attente|批准|待处理|审批|одобр|موافق",
    re.IGNORECASE)


def asks_about_state(text: str) -> bool:
    """Whether ``text`` asks about what waits for the person (deterministic word match; a model plays no part)."""
    return bool(_ABOUT_STATE.search(text or ""))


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


def _clock(now: float, zone: Optional[local_time.Zone] = None) -> str:
    """The time on the person's own clock (agentic_os.local_time: the zone their browser reported, else this computer's), with the zone's
    name when it has one of letters ("14:55:57 CET"), else its offset ("14:55:57 UTC+05:30"). It used to be UTC whatever the person's zone."""
    zone = zone or local_time.resolve()
    if zone.tzinfo is None:
        t = time.localtime(now)
        hms, abbr, off = f"{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d}", getattr(t, "tm_zone", "") or "", getattr(t, "tm_gmtoff", None)
    else:
        d = _dt.datetime.fromtimestamp(now, zone.tzinfo)
        hms, abbr = f"{d.hour:02d}:{d.minute:02d}:{d.second:02d}", d.tzname() or ""
        delta = d.utcoffset()
        off = int(delta.total_seconds()) if delta is not None else None
    if abbr.isalpha():
        return f"{hms} {abbr}"
    if off is None:
        return hms
    sign, m = ("+" if off >= 0 else "-"), abs(int(off)) // 60
    return f"{hms} UTC{sign}{m // 60:02d}:{m % 60:02d}"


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


def sentence(pending: Pending, now: Optional[float] = None, zone: Optional[local_time.Zone] = None) -> str:
    return f"From this app, at {_clock(time.time() if now is None else now, zone)}: {words(pending)}"


def payload(pending: Pending, now: Optional[float] = None, zone: Optional[local_time.Zone] = None) -> Dict[str, Any]:
    """The same statement as data, for a screen that wants to mark it old: ``state``, whether it is ``authoritative``, the counts, the reason, and when it was read."""
    at = time.time() if now is None else now
    # read_at_words: the time label the sentence uses, so a screen's note under it shows the same clock (not a second one in UTC)
    return {**pending.as_dict(), "read_at": at, "read_at_words": _clock(at, zone), "sentence": sentence(pending, at, zone)}


def zone_of(ctx: Optional[Dict[str, Any]]) -> local_time.Zone:
    """The person's zone from what their browser sent with the request (``tz``, ``tz_offset_minutes``), else this computer's."""
    ctx = ctx if isinstance(ctx, dict) else {}
    tz, off = ctx.get("tz"), ctx.get("tz_offset_minutes")
    return local_time.resolve(tz if local_time.valid_tz_name(tz) else None, off if local_time.valid_offset(off) else None)


def statement(provider: Any, now: Optional[float] = None, zone: Optional[local_time.Zone] = None) -> "tuple[str, Dict[str, Any]]":
    """(the app's sentence, its data) for this request, read now."""
    pending = read(provider)
    at = time.time() if now is None else now
    return sentence(pending, at, zone), payload(pending, at, zone)
