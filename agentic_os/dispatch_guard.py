"""The production fail-closed guard for provider clients: a client's send or write method acts only when a dispatch ticket from the boundary is in force.

``OutboundBoundary`` (``outbound.py``) makes one provider effect happen: decide, reserve, send, settle, receipt. It does that through an adapter that
holds a ticket. A provider client that exists outside the boundary (``send_email``, a publisher, a CRM write client) is a second way to the same
provider; this module is the **shared** rule that closes it, not a second authorizer:

* ``@provider_effect(operation, provider=...)`` on a client's send/write method (or ``require_dispatch(...)`` inside it where the verb is chosen at run
  time) refuses the call unless one of the following holds, and says which in an audit record:

  1. **a boundary dispatch is active**: ``GovernedAdapter.deliver`` verified the ticket the boundary's own mint issued for this effect and entered
     :func:`boundary_dispatch` for the duration of the provider call. The effect's operation (and provider, when the client names one) must be the
     client's own, so a ticket for a CRM write does not let a message client send.
  2. **an equivalent enforcement is active**: :func:`equivalent_enforcement` is entered by ``GovernedWrites`` only after it verified the Mission
     Runtime's approval, the inputs digest, the idempotency key and the tenant's kill switch (``tests/test_boundary_equivalence.py`` proves each).
     It is a named, audited path, not a switch; an AST test allows it in that one module.
  3. **a local, explicit opt-in** and the profile is not production: ``AGENTIC_OS_ALLOW_DIRECT_PROVIDER`` is set, or the call is inside
     :func:`direct_provider_opt_in`. The use is recorded in the audit sink and logged once per operation; it is never silent.

* In the **production** profile (``AGENTIC_OS_PROFILE=production``; an unset profile in a packaged build counts as production) only 1 and 2 hold. An
  opt-in is refused, and the refusal is recorded. Anything the profile code cannot decide is treated as production.

The audit sink is process-local (``direct_audit()``) and, when ``AGENTIC_OS_DIRECT_PROVIDER_AUDIT`` names a file, appended there as JSON lines. It is the
record of the **exceptions** (refusals and opt-ins); the boundary's own hash-chained audit records the dispatches it made.

It sits at the top of the package and imports nothing from ``integration/`` so any client can import it without a cycle. Which code may enter :func:`boundary_dispatch` and
:func:`equivalent_enforcement` is pinned by ``tests/test_boundary_inventory.py`` (an AST scan), so a client cannot grant itself authority.
"""
from __future__ import annotations

import contextlib
import contextvars
import functools
import inspect
import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Sequence, Tuple, Union

ENV_OPT_IN = "AGENTIC_OS_ALLOW_DIRECT_PROVIDER"
ENV_AUDIT_FILE = "AGENTIC_OS_DIRECT_PROVIDER_AUDIT"
_log = logging.getLogger("agentic_os.dispatch_guard")


class DirectProviderRefused(PermissionError):
    """A provider client was asked to act with no authority in force. Nothing was sent. ``code`` is stable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _Authority:
    kind: str                           # "boundary" | "equivalent"
    ref: str                            # effect id (boundary) or the request id (equivalent)
    provider: str = ""
    operation: str = ""
    detail: str = ""


_ACTIVE: "contextvars.ContextVar[Optional[_Authority]]" = contextvars.ContextVar("aos_dispatch_authority", default=None)
_OPT_IN: "contextvars.ContextVar[str]" = contextvars.ContextVar("aos_direct_provider_opt_in", default="")


# ═══ the audit of exceptions ═══════════════════════════════════════════════════════════════════════════
_AUDIT: Deque[Dict[str, Any]] = deque(maxlen=2000)
_AUDIT_LOCK = threading.Lock()
_ANNOUNCED: set = set()


def _record(decision: str, *, operation: str, provider: str, client: str, reason: str, profile: str, authority: Optional[_Authority] = None) -> Dict[str, Any]:
    row = {"at": time.time(), "decision": decision, "operation": operation, "provider": provider, "client": client, "profile": profile, "reason": reason,
           **({"authority": authority.kind, "ref": authority.ref} if authority else {})}
    with _AUDIT_LOCK:
        _AUDIT.append(row)
    path = os.environ.get(ENV_AUDIT_FILE, "").strip()
    if path:
        try:
            from agentic_os._platform.files import append_line   # noqa: PLC0415 (a locked append: two processes never interleave one record)
            append_line(path, json.dumps(row, sort_keys=True))
        except Exception:   # noqa: BLE001
            _log.warning("the direct-provider audit file %s could not be written", path)
    return row


def direct_audit() -> List[Dict[str, Any]]:
    """The recorded exceptions of this process (refusals, opt-ins), oldest first."""
    with _AUDIT_LOCK:
        return list(_AUDIT)


def clear_direct_audit() -> None:
    with _AUDIT_LOCK:
        _AUDIT.clear()
    _ANNOUNCED.clear()


# ═══ the profile ═══════════════════════════════════════════════════════════════════════════════════════
def _profile() -> str:
    """The execution profile; anything that cannot be decided is production (fail closed)."""
    try:
        from agentic_os.mission.profile import profile   # noqa: PLC0415
        return profile()
    except Exception:   # noqa: BLE001
        return "production"


def _opted_in() -> str:
    explicit = _OPT_IN.get()
    if explicit:
        return explicit
    v = os.environ.get(ENV_OPT_IN, "").strip()
    return v if v and v.lower() not in ("0", "false", "no", "off") else ""


# ═══ who may grant authority ═══════════════════════════════════════════════════════════════════════════
@contextlib.contextmanager
def boundary_dispatch(effect_id: str, provider: str, operation: str) -> Iterator[None]:
    """Entered by ``GovernedAdapter.deliver`` after it verified a ticket the boundary's mint issued for ``effect_id``. Nothing else may call it
    (``tests/test_boundary_inventory.py``)."""
    tok = _ACTIVE.set(_Authority("boundary", effect_id, provider.lower(), operation))
    try:
        yield
    finally:
        _ACTIVE.reset(tok)


@contextlib.contextmanager
def equivalent_enforcement(kind: str, ref: str, *, detail: str = "") -> Iterator[None]:
    """Entered by ``GovernedWrites`` once the Mission Runtime's approval, the inputs digest, the idempotency key and the kill switch have been
    checked for request ``ref``. It authorizes the client calls the approved action makes, for any operation. Nothing else may call it."""
    tok = _ACTIVE.set(_Authority("equivalent", f"{kind}:{ref}", detail=detail))
    try:
        yield
    finally:
        _ACTIVE.reset(tok)


@contextlib.contextmanager
def direct_provider_opt_in(reason: str) -> Iterator[None]:
    """An explicit local opt-in (development and test profiles only) to call a provider client without the boundary. Recorded on every use."""
    if not reason.strip():
        raise ValueError("a direct-provider opt-in must say why")
    tok = _OPT_IN.set(reason.strip())
    try:
        yield
    finally:
        _OPT_IN.reset(tok)


# ═══ the check ═════════════════════════════════════════════════════════════════════════════════════════
def _providers(p: Union[str, Sequence[str]]) -> Tuple[str, ...]:
    return (p.lower(),) if isinstance(p, str) else tuple(x.lower() for x in p)


def require_dispatch(operation: str, provider: Union[str, Sequence[str]] = "*", *, client: str = "") -> None:
    """Raise :class:`DirectProviderRefused` unless an authority is in force for this client call (see the module docstring). Cheap and side-effect free
    except for the audit record of an exception. ``operation="*"`` (a shared transport helper that does not know which operation it serves) accepts a
    dispatch for any operation; a named operation must match the dispatch's."""
    auth = _ACTIVE.get()
    wanted = _providers(provider)
    if auth is not None:
        if auth.kind == "equivalent":
            return
        if operation != "*" and auth.operation != operation:
            _record("refused", operation=operation, provider=",".join(wanted), client=client, profile="*", authority=auth,
                    reason=f"the active dispatch is for {auth.operation}, not {operation}")
            raise DirectProviderRefused("ticket_operation_mismatch", f"{client or 'a provider client'} was called under a dispatch for {auth.operation}, not {operation}: nothing was sent")
        if "*" not in wanted and auth.provider not in wanted:
            _record("refused", operation=operation, provider=",".join(wanted), client=client, profile="*", authority=auth,
                    reason=f"the active dispatch is for provider {auth.provider}")
            raise DirectProviderRefused("ticket_provider_mismatch", f"{client or 'a provider client'} serves {','.join(wanted)}; the active dispatch is for {auth.provider}: nothing was sent")
        return
    prof = _profile()
    if prof == "production":
        _record("refused", operation=operation, provider=",".join(wanted), client=client, profile=prof, reason="no dispatch ticket in the production profile")
        raise DirectProviderRefused("no_dispatch_ticket", f"{client or 'a provider client'} performs {operation} only behind the outbound boundary in the production profile: "
                                    "nothing was sent")
    why = _opted_in()
    if not why:
        _record("refused", operation=operation, provider=",".join(wanted), client=client, profile=prof, reason="no explicit opt-in")
        raise DirectProviderRefused("direct_provider_not_opted_in", f"{client or 'a provider client'} performs {operation} only behind the boundary or with an explicit opt-in "
                                    f"({ENV_OPT_IN}=<why> or direct_provider_opt_in()): nothing was sent")
    _record("opt_in", operation=operation, provider=",".join(wanted), client=client, profile=prof, reason=why)
    key = (operation, client)
    if key not in _ANNOUNCED:
        _ANNOUNCED.add(key)
        _log.warning("direct provider call without the outbound boundary: %s by %s (opt-in: %s)", operation, client or "?", why)


def provider_effect(operation: str, provider: Union[str, Sequence[str]] = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator for a client method that makes an external write, send, publish or charge. The check runs before the body."""
    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        name = f"{fn.__module__.rsplit('.', 1)[-1]}.{fn.__qualname__}"
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def awrapper(*a: Any, **k: Any) -> Any:
                require_dispatch(operation, provider, client=name)
                return await fn(*a, **k)
            wrapper: Callable[..., Any] = awrapper
        else:
            @functools.wraps(fn)
            def wrapper(*a: Any, **k: Any) -> Any:                  # type: ignore[misc]
                require_dispatch(operation, provider, client=name)
                return fn(*a, **k)
        wrapper.__provider_effect__ = {"operation": operation, "provider": list(_providers(provider))}     # type: ignore[attr-defined]
        return wrapper
    return deco
