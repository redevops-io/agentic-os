"""Shared helpers for the delegation contracts: one refusal type with a machine-readable code, and the agent rule."""
from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Iterable, Tuple

from runtime_contracts.integration._common import IntegrationContractError, instant, require_ident

AGENT_PREFIX = "agent:"


class DelegationContractError(ValueError):
    """A record or an operation that does not satisfy its contract. ``code`` names the rule, for a caller that must
    report it; the message is for a person. Raised at construction, so an invalid record never exists."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def is_agent_principal(principal_id: object) -> bool:
    """Every agent principal id starts with ``agent:`` (a tenant's agent, a customer's agent, a runtime agent). A person
    never does. Anything that is not text is treated as an agent: it can never be the person an approval needs."""
    return not isinstance(principal_id, str) or principal_id.startswith(AGENT_PREFIX)


def ident(value: object, *, what: str) -> str:
    try:
        return require_ident(value, what=what)  # type: ignore[arg-type]
    except IntegrationContractError as e:
        raise DelegationContractError("invalid_field", str(e)) from None


def when(value: object, *, what: str):
    try:
        return instant(value, what=what)  # type: ignore[arg-type]
    except IntegrationContractError as e:
        raise DelegationContractError("invalid_field", str(e)) from None


def explicit_names(values: Iterable[object], *, what: str) -> Tuple[str, ...]:
    """Sorted, de-duplicated, each an identifier naming one thing (no ``*``, ``?`` or ``[``)."""
    out = set()
    for v in values:
        name = ident(v, what=what)
        if any(c in name for c in "*?["):
            raise DelegationContractError("wildcard_refused", f"{what} must name one thing, not a pattern (got {name!r})")
        out.add(name)
    return tuple(sorted(out))


def matches_any(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatchcase(name, p) for p in patterns)


def minor(value: object, *, what: str, positive: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < (1 if positive else 0):
        raise DelegationContractError("invalid_field", f"{what} must be a {'positive' if positive else 'non-negative'} integer")
    return value
