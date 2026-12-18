"""Policy-scoped capability registry (plan §3.3).

The fleet may declare many capabilities; a given principal must see only the subset its
identity + scopes permit. The agent-visible list (and therefore the MCP tool list) is *derived*
from this filter — the plan's invariant that a hidden capability can be neither enumerated nor
invoked (plan §13 Phase-1 acceptance, §18 non-goals) lives here and in the pipeline.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Protocol, Tuple

from agentic_os.overlays import Principal, identity_provider

from .contracts import CapabilityManifest, GatewayPrincipal, GatewayRequest


_log = logging.getLogger("agentic_os.agent_gateway")

#: The ONLY codes an external caller can receive for an exception. A code is never parsed out of an arbitrary message: an exception maps to one of
#: these when its message starts with one (the sandbox and posture layers raise exactly these), or when it names one in a ``public_code`` attribute.
PUBLIC_ERROR_CODES = frozenset({
    "capability_error",                 # the default: a handler or port raised and nothing more is said
    "gateway_error",                    # a gateway seam (authority, budget, approvals, egress, audit, authorizer) itself raised
    "audit_unavailable",                # the audit log cannot be written, so the call was refused before anything was done
    "duration_exceeded",
    "memory_ceiling_unenforceable",
    "execution_class_denied",
    "idempotency_conflict",             # an idempotency key was reused for a different request (arguments, caller scope or capability)
    "idempotency_in_progress",          # the first call under this idempotency key has not finished
    "mission_grants_not_configured",    # the deployment has not set the grants of delegated missions (AGENTIC_OS_MISSION_GRANTS_GATEWAY)
    "duplicate_action",                 # the same business action (its declared business key) is already open, unresolved or done
})
_CONTAINED_FAILURE = re.compile(r"contained_failure\(rc=-?\d{1,4}\)")          # the sandbox's exit-status code; its stderr is never part of it
_LOG_TEXT_MAX = 4000


def _neutralise(text: str) -> str:
    """Escape control characters (newlines included) so exception text cannot start a new log line, and bound its size."""
    out = []
    for ch in text[:_LOG_TEXT_MAX]:
        o = ord(ch)
        out.append(f"\\x{o:02x}" if o < 32 or o in (127, 0x85, 0x2028, 0x2029) else ch)
    return "".join(out) + ("...[truncated]" if len(text) > _LOG_TEXT_MAX else "")


def _public_code(exc: BaseException, default: str) -> str:
    named = getattr(exc, "public_code", None)
    if isinstance(named, str) and named in PUBLIC_ERROR_CODES:
        return named
    try:
        token = str(exc).strip().split(":", 1)[0].strip()
    except Exception:  # noqa: BLE001 - a hostile __str__ must not break the error path
        return default
    if token in PUBLIC_ERROR_CODES or _CONTAINED_FAILURE.fullmatch(token):
        return token
    return default


def client_safe_error(exc: BaseException, *, where: str = "", request_id: str = "", default: str = "capability_error",
                      redact: bool = False) -> str:
    """The only part of an exception an external caller may see: a code from the fixed set ``PUBLIC_ERROR_CODES`` (or
    ``contained_failure(rc=N)``), otherwise ``default``. The code is chosen from the allow-list, never copied out of the message.

    The full exception, with its traceback, goes to the server log (logger ``agentic_os.agent_gateway``, WARNING), together with the
    capability and the request id the caller also receives, so a report can be matched to a log line. The log therefore holds the raw
    exception text by design: treat it as sensitive. Control characters are escaped so the text cannot forge a log line.

    ``redact`` (a call a customer's agent made): the log gets the exception type and where it was raised, never its text, so nothing a
    handler put in an exception message (a connector's credential, another customer's data) is written for such a call."""
    try:
        import traceback as _tb
        if redact:
            frames = _tb.extract_tb(exc.__traceback__)
            detail = type(exc).__name__ + (f" at {frames[-1].filename}:{frames[-1].lineno}" if frames else "") + " (message withheld)"
        else:
            detail = "".join(_tb.format_exception(type(exc), exc, exc.__traceback__))
    except Exception:  # noqa: BLE001
        detail = type(exc).__name__
    _log.warning("capability %s raised %s (request %s): %s", _neutralise(where or "?"), type(exc).__name__, _neutralise(request_id or "?"),
                 _neutralise(detail))
    return _public_code(exc, default)


@dataclass(frozen=True)
class HandlerResult:
    """What a DIRECT capability handler returns to the pipeline (before egress filtering)."""
    ok: bool
    output: object = None
    data_classes: Tuple = ()
    source_refs: Tuple[str, ...] = ()
    evidence_refs: Tuple[str, ...] = ()
    error: str = ""
    note: str = ""                      # a short, non-secret sentence for the caller (why a result is empty), never data
    #: with ok=False only: the handler refused before anything was applied (a closed window, its own validation). A business action's
    #: reservation is then returned instead of being kept UNKNOWN, so the corrected action may be submitted again (business_keys.py).
    not_applied: bool = False


class CapabilityHandler(Protocol):
    """Fulfils a DIRECT capability. Receives the request and the GovernedEnvelope built for it
    (``None`` for reads). MUST NOT bypass governance — it is only reached after the pipeline's
    permission/risk/approval/egress decisions. Should raise nothing user-facing; return an error."""

    def __call__(self, request: GatewayRequest, envelope: object) -> HandlerResult: ...


# authorize(principal, permission) -> bool ; defaults to the process identity plane (deny-by-default)
Authorizer = Callable[[Principal, str], bool]


def _default_authorizer(principal: Principal, permission: str) -> bool:
    return identity_provider().authorize(principal, permission)


@dataclass
class CapabilityRegistry:
    """Registered capabilities + their DIRECT handlers. MISSION capabilities need no handler
    (the pipeline routes them to the Mission Runtime)."""

    _manifests: Dict[str, CapabilityManifest] = field(default_factory=dict)
    _handlers: Dict[str, CapabilityHandler] = field(default_factory=dict)

    def register(self, manifest: CapabilityManifest,
                 handler: Optional[CapabilityHandler] = None) -> "CapabilityRegistry":
        from .contracts import CapabilityKind
        if manifest.name in self._manifests:
            raise ValueError(f"capability already registered: {manifest.name}")
        if manifest.kind is CapabilityKind.DIRECT and handler is None:
            raise ValueError(f"DIRECT capability {manifest.name} requires a handler")
        if manifest.kind is CapabilityKind.MISSION and handler is not None:
            raise ValueError(f"MISSION capability {manifest.name} must not carry a handler "
                             "(it is routed to the Mission Runtime)")
        self._manifests[manifest.name] = manifest
        if handler is not None:
            self._handlers[manifest.name] = handler
        return self

    def get(self, name: str) -> Optional[CapabilityManifest]:
        return self._manifests.get(name)

    def handler(self, name: str) -> Optional[CapabilityHandler]:
        return self._handlers.get(name)

    def all(self) -> Tuple[CapabilityManifest, ...]:
        return tuple(self._manifests.values())

    # ── the per-principal filter ────────────────────────────────────────────────
    def _permitted(self, m: CapabilityManifest, gp: GatewayPrincipal,
                   authorize: Authorizer) -> bool:
        # 0. a customer's agent sees only the customer-facing capabilities, whatever else a deployment registers (and whether or not they
        #    declare a permission): visibility == permission, so the rest cannot be named or called by it either.
        from .principals import CUSTOMER_FACING, is_customer_agent   # noqa: PLC0415
        if is_customer_agent(gp) and m.name not in CUSTOMER_FACING:
            return False
        # 1. OAuth scopes: the token must carry every scope the capability declares.
        if not set(m.scopes).issubset(set(gp.scopes)):
            return False
        # 2. permissions: the identity plane must grant every required permission (deny-by-default).
        return all(authorize(gp.principal, perm) for perm in m.permissions)

    def visible_for(self, gp: GatewayPrincipal,
                    authorize: Optional[Authorizer] = None) -> List[CapabilityManifest]:
        """The capabilities this principal may see — the source of the MCP tool list."""
        auth = authorize or _default_authorizer
        return [m for m in self._manifests.values() if self._permitted(m, gp, auth)]

    def is_visible(self, name: str, gp: GatewayPrincipal,
                   authorize: Optional[Authorizer] = None) -> bool:
        m = self._manifests.get(name)
        if m is None:
            return False
        return self._permitted(m, gp, authorize or _default_authorizer)
