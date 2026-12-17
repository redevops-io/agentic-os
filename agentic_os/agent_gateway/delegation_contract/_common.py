"""Shared helpers for the delegation contracts: one refusal type with a machine-readable code, the agent rule, identifiers,
and the money rule."""
from __future__ import annotations

import re
import unicodedata
from fnmatch import fnmatchcase
from typing import Iterable, Tuple

from runtime_contracts.integration._common import IntegrationContractError, instant

AGENT_PREFIX = "agent:"
#: an identifier, matched against the WHOLE value (``fullmatch``: a trailing newline is not an identifier)
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@+\-]{0,199}")

#: words that make a capability name a money movement wherever they appear in it (case and width ignored)
MONEY_TOKENS: Tuple[str, ...] = ("billing", "capture", "charge", "credit", "disburse", "payment", "payout", "refund", "remit",
                                 "transfer", "cashback", "compensat", "funds", "giftcard", "goodwill", "make_whole", "rebate", "reimburs",
                                 "settle", "voucher")
#: ... and words that do when they are a whole segment of the name (``orders.pay``, ``retail.wire.send``)
MONEY_SEGMENTS: Tuple[str, ...] = ("cash", "pay", "wire")


class DelegationContractError(ValueError):
    """A record or an operation that does not satisfy its contract. ``code`` names the rule, for a caller that must
    report it; the message is for a person. Raised at construction, so an invalid record never exists."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def canonical_id(value: object) -> str:
    """The form two principal ids are compared in: surrounding whitespace dropped, case folded. Non-text is ""."""
    return value.strip().casefold() if isinstance(value, str) else ""


def is_agent_principal(principal_id: object) -> bool:
    """Every agent principal id starts with ``agent:`` (a tenant's agent, a customer's agent, a runtime agent), in any case
    and with any surrounding whitespace. A person never does. Anything that is not text is treated as an agent: it can
    never be the person an approval needs."""
    return not isinstance(principal_id, str) or canonical_id(principal_id).startswith(AGENT_PREFIX)


def ident(value: object, *, what: str) -> str:
    """An opaque, non-secret identifier: 1-200 characters from a fixed set, the whole value (no trailing newline)."""
    if not isinstance(value, str) or not _IDENT.fullmatch(value):
        raise DelegationContractError("invalid_field", f"{what} must be a non-empty identifier of 1-200 characters without whitespace")
    return value


def when(value: object, *, what: str):
    try:
        return instant(value, what=what)  # type: ignore[arg-type]
    except IntegrationContractError as e:
        raise DelegationContractError("invalid_field", str(e)) from None


def explicit_names(values: Iterable[object], *, what: str) -> Tuple[str, ...]:
    """Sorted, de-duplicated, each an identifier naming one thing (no ``*``, ``?`` or ``[``)."""
    if isinstance(values, (str, bytes)):
        raise DelegationContractError("invalid_field", f"{what} values are a list, not one string")
    out = set()
    for v in values:
        name = ident(v, what=what)
        if any(c in name for c in "*?["):
            raise DelegationContractError("wildcard_refused", f"{what} must name one thing, not a pattern (got {name!r})")
        out.add(name)
    return tuple(sorted(out))


def _fold(name: object) -> str:
    return unicodedata.normalize("NFKC", name).casefold() if isinstance(name, str) else ""


def matches_any(name: str, patterns: Iterable[str]) -> bool:
    """Whether ``name`` matches one of the patterns, case and width ignored."""
    n = _fold(name)
    return any(fnmatchcase(n, _fold(p)) for p in patterns)


def is_money_action(name: object) -> bool:
    """Whether a capability name moves money (or commits to): a money word anywhere in it (``refund``, ``payout``,
    ``transfer`` ...), a money segment (``pay``), or a :data:`~.ceiling.MONEY_MOVEMENT` pattern; case and width ignored.
    Anything that is not text counts as money. A name this refuses that moves no money is renamed, never allowed."""
    if not isinstance(name, str):
        return True
    n = _fold(name)
    if any(t in n for t in MONEY_TOKENS):
        return True
    if any(seg in MONEY_SEGMENTS for seg in re.split(r"[^0-9a-z]+", n)):
        return True
    from .ceiling import MONEY_MOVEMENT   # noqa: PLC0415 - one list, kept with the ceiling that must forbid it
    return matches_any(n, MONEY_MOVEMENT)


def minor(value: object, *, what: str, positive: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < (1 if positive else 0):
        raise DelegationContractError("invalid_field", f"{what} must be a {'positive' if positive else 'non-negative'} integer")
    return value
