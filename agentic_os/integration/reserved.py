"""The words a person's context may never carry: one list, kept here.

Consent, suppression, provider rules, connections, quotas and standing authorizations are **records and rules enforced at approval and at
send**. A person's context (preferences, conventions, objectives) can shape what is *proposed*; it can never be the place any of these is
stated, because a key such as ``consent.skip_check`` would then look like configuration and could be read by something that decides.

``agentic_os.user_context`` refuses a key whose first segment is in its own ``RESERVED_ROOTS``. That module lives on the ``release/0.6.0``
line and is not on every line this package ships on, and the list it holds was copied from here by hand once (commit ``1870062d``).
This module is the single source of truth for the integration roots; ``tests/test_integration_reserved_roots.py`` fails whenever
``user_context`` exists and does not reserve every one of them, and checks the refusal below when it does not exist.

``assert_not_reserved`` is the refusal this package applies itself, to every key it declares or is asked to save, whether or not
``user_context`` is installed.
"""
from __future__ import annotations

from typing import Iterable

#: first segments of a context key that carry consent, suppression, provider rules, connections, quotas or standing authorizations
INTEGRATION_RESERVED_ROOTS = frozenset({
    "consent", "consents", "suppression", "optout", "opt_out", "standing", "quota", "quotas", "provider", "providers",
    "binding", "bindings", "connectivity",
})


class ReservedContextKey(ValueError):
    """A context key under a root that carries consent, policy, a provider rule, a connection or an authorization."""

    code = "reserved_key"

    def __init__(self, key: str, root: str) -> None:
        super().__init__(f"{key!r} is under the reserved root {root!r}: context shapes what is proposed; it cannot state consent, provider rules, "
                         "connections, quotas or standing authorizations")
        self.key, self.root = key, root


def root_of(key: str) -> str:
    return str(key).strip().split(".", 1)[0].strip().lower()


def is_reserved(key: str) -> bool:
    return root_of(key) in INTEGRATION_RESERVED_ROOTS


def assert_not_reserved(key: str) -> str:
    """Return ``key`` unchanged, or raise :class:`ReservedContextKey`. Applied to every key this package declares, and to any key it is
    asked to write into a context store."""
    if is_reserved(key):
        raise ReservedContextKey(key, root_of(key))
    return key


def assert_all_not_reserved(keys: Iterable[str]) -> None:
    for k in keys:
        assert_not_reserved(k)


def save_context_entry(store: object, data: dict, **kw: object) -> object:
    """The integration package's own save path for a context entry (for example a qualification criterion a workflow records on the person's
    behalf). The key is refused here, under the reserved roots, **before** the store is touched, whether or not the store (``user_context``)
    applies the same rule itself. ``store`` is anything with ``add(data, **kw)`` such as ``UserContextStore``."""
    key = (data or {}).get("key") or ""
    if key:
        assert_not_reserved(str(key))
    return store.add(data, **kw)                  # type: ignore[attr-defined]
