"""Bearer-token gate shared by the control surfaces that can mutate state (invoke / approve / deploy).

Policy (fail closed): the mutating endpoints require ``Authorization: Bearer <AGENTIC_OS_CONTROL_TOKEN>``
(constant-time compare). When the token is NOT configured they refuse to serve (503 with a clear message)
rather than run open. This gate is for the mutating endpoints; reads of non-public state are gated elsewhere (the control plane's fleet
credential, the mission gate), and only deliberately public reads (liveness, static pages, the capability catalogue) stay open.
"""
from __future__ import annotations

import hmac
import os
import time
from dataclasses import dataclass
from typing import Mapping, Optional

ENV_TOKEN = "AGENTIC_OS_CONTROL_TOKEN"
ENV_TENANT_TOKENS = "AGENTIC_OS_TENANT_TOKENS"   # "acme=<token>,globex=<token>" -> tenant-scoped callers
ENV_APPROVER_TOKENS = "AGENTIC_OS_APPROVER_TOKENS"  # "acme=<token>" -> distinct approver credential per tenant (optional)
ENV_TENANT_LIMITS = "AGENTIC_OS_TENANT_LIMITS"    # JSON {"acme": {"policy_refs": ["crm:read"], "budget_usd": 25}}
ENV_OPERATOR_ANON = "AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS"  # "1" = operator /invoke open when NO token is set (dev only)
ENV_GATE_READS = "AGENTIC_OS_GATE_READS"          # default ON; "0"/"false"/"off" opts OUT (unsafe off loopback)
# KD-4: the caller credential of an operator's /invoke has its OWN header, because ``Authorization: Bearer`` is where an enterprise identity layer reads the END USER's token.
CONTROL_HEADER = "X-Control-Token"


def _env(environ: "Optional[Mapping[str, str]]") -> "Mapping[str, str]":
    """The token tables are read from ``environ`` when a caller supplies one (the AOS-DD operator file), else from the process
    environment. Supplying a mapping never writes to ``os.environ``."""
    return os.environ if environ is None else environ


def configured_token(*, environ: "Optional[Mapping[str, str]]" = None) -> str:
    return _env(environ).get(ENV_TOKEN, "").strip()


def bearer_of(authorization: "str | None") -> str:
    if not authorization:
        return ""
    scheme, _, value = authorization.strip().partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def token_matches(presented: str, expected: str) -> bool:
    return bool(expected) and bool(presented) and hmac.compare_digest(
        presented.encode("utf-8"), expected.encode("utf-8"))


def require_control_token(authorization: "str | None") -> None:
    """Raise HTTPException 503 (token unset) or 401 (missing/wrong token). Returns None when authorised."""
    from fastapi import HTTPException  # noqa: PLC0415
    expected = configured_token()
    if not expected:
        raise HTTPException(503, f"mutating endpoints are disabled: {ENV_TOKEN} is not set. Set it to a long "
                                 "random secret and send 'Authorization: Bearer <token>'.")
    if not token_matches(bearer_of(authorization), expected):
        raise HTTPException(401, "invalid or missing bearer token", headers={"WWW-Authenticate": "Bearer"})


class ConfigError(ValueError):
    """Misconfigured token env (duplicate / colliding tokens). Fail closed rather than make a token unreachable."""


@dataclass(frozen=True)
class Caller:
    """Who a valid token represents. ``tenant is None`` = the unscoped admin token (all tenants);
    otherwise the caller may only see/act on missions whose ``tenant`` equals this value.
    ``role``: "admin" | "requester" (tenant token) | "approver" (AGENTIC_OS_APPROVER_TOKENS)."""
    tenant: "str | None" = None
    role: str = "admin"
    anonymous: bool = False      # True only for the explicit local-development "no credential" caller: it is NOT an authenticated identity


def _parse_pairs(env: str, *, environ: "Optional[Mapping[str, str]]" = None) -> "dict[str, str]":
    out: dict[str, str] = {}
    for part in _env(environ).get(env, "").split(","):
        tenant, sep, tok = part.strip().partition("=")
        tenant, tok = tenant.strip(), tok.strip()
        if sep and tenant and tok:
            if tenant in out:
                raise ConfigError(f"{env}: tenant {tenant!r} listed twice")
            out[tenant] = tok
    return out


def tenant_tokens(*, environ: "Optional[Mapping[str, str]]" = None) -> "dict[str, str]":
    """Parse ``AGENTIC_OS_TENANT_TOKENS`` (``tenant=token`` pairs; malformed entries are ignored). Raises ConfigError
    if a token is shared by two tenants or equals the admin token (it would silently widen or shadow scope)."""
    out = _parse_pairs(ENV_TENANT_TOKENS, environ=environ)
    admin = configured_token(environ=environ)
    seen: dict[str, str] = {}
    for tenant, tok in out.items():
        if tok == admin:
            raise ConfigError(f"{ENV_TENANT_TOKENS}: tenant {tenant!r} token equals {ENV_TOKEN}")
        if tok in seen:
            raise ConfigError(f"{ENV_TENANT_TOKENS}: tenants {seen[tok]!r} and {tenant!r} share the same token")
        seen[tok] = tenant
    return out


def approver_tokens(*, environ: "Optional[Mapping[str, str]]" = None) -> "dict[str, str]":
    """Parse ``AGENTIC_OS_APPROVER_TOKENS`` (same ``tenant=token`` shape). Approver tokens must be distinct from the
    admin and tenant tokens and from each other."""
    out = _parse_pairs(ENV_APPROVER_TOKENS, environ=environ)
    taken = {configured_token(environ=environ), *tenant_tokens(environ=environ).values()} - {""}
    seen: set[str] = set()
    for tenant, tok in out.items():
        if tok in taken or tok in seen:
            raise ConfigError(f"{ENV_APPROVER_TOKENS}: tenant {tenant!r} token is not distinct from the other tokens")
        seen.add(tok)
    return out


def separation_applies(tenant: "str | None") -> bool:
    """Separation of duties, per tenant: once a tenant has its own approver credential, that tenant's requester credential no
    longer decides. Another tenant's approver changes nothing for it. It is about DECIDING only: a requester stays
    identified, with its own tenant's access. An expired approver still counts (expiry must never switch this off), and a
    token table that cannot be read applies it."""
    try:
        return tenant in approver_tokens()
    except ConfigError:
        return True


def tenant_limits(tenant: str) -> "tuple[list[str], float | None]":
    """Server-side ceiling for a tenant caller: (allowed grants, max budget USD or None = default cap).

    Read from ``AGENTIC_OS_TENANT_LIMITS``. A tenant with no entry gets NO grants (fail closed), and a
    wildcard grant in the config is ignored: grants are never a wildcard for a tenant caller.
    """
    import json  # noqa: PLC0415
    import math  # noqa: PLC0415
    raw = os.environ.get(ENV_TENANT_LIMITS, "").strip()
    if not raw:
        return [], None
    try:
        cfg = json.loads(raw)
    except ValueError as e:
        raise ConfigError(f"{ENV_TENANT_LIMITS}: not valid JSON") from e
    if not isinstance(cfg, dict):
        raise ConfigError(f"{ENV_TENANT_LIMITS}: expected an object keyed by tenant")
    entry = cfg.get(tenant)
    if not isinstance(entry, dict):
        return [], None
    refs = [r for r in (entry.get("policy_refs") or []) if isinstance(r, str) and r and not _broad_tenant_ref(tenant, r)]
    cap = entry.get("budget_usd")
    if cap is not None:
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap < 0:
            raise ConfigError(f"{ENV_TENANT_LIMITS}: budget_usd for {tenant!r} must be a finite number >= 0")
        cap = float(cap)
    return refs, cap


_PATTERN_CHARS = frozenset("*?[")
_NAMESPACE_END = (":", ".", "/")
_ignored_logged: set = set()


def _broad_tenant_ref(tenant: str, ref: str) -> bool:
    """True for a tenant permission entry that would match across namespaces where a route compares by pattern
    (``app_kit/route_authz.py`` uses ``fnmatchcase``): its namespace, the part before the first ``:``, ``.`` or ``/``, is empty
    or holds a pattern character ('*', '*:*', '*.*', '*a*', '?x:read', '[a-z]:*'). Such an entry is ignored, and logged once.
    What remains is a pattern after a literal namespace ('app:*'), which matches that namespace's route permissions only; it
    never becomes a mission grant (mission grants are exact names: grants.validate refuses a pattern)."""
    cut = min((i for i in (ref.find(c) for c in _NAMESPACE_END) if i >= 0), default=len(ref))
    head = ref[:cut]
    if head and not (_PATTERN_CHARS & set(head)):
        return False
    if (tenant, ref) not in _ignored_logged:
        _ignored_logged.add((tenant, ref))
        import logging  # noqa: PLC0415
        logging.getLogger(__name__).warning("%s: tenant %r entry %r is ignored: a permission pattern needs a literal namespace "
                                            "(for example 'app:*'), and '*' alone or in the namespace would match every "
                                            "application's permissions", ENV_TENANT_LIMITS, tenant, ref)
    return True


def tenant_expiry(tenant: str, *, environ: "Optional[Mapping[str, str]]" = None) -> "float | None":
    """When this tenant's credentials stop working: epoch seconds from ``expires_at`` in ``AGENTIC_OS_TENANT_LIMITS``
    (an RFC 3339 time WITH its offset, or epoch seconds); ``None`` when the entry sets none. A value that cannot be read
    is ``0.0``, that is already expired: a typo must never turn a temporary credential into a standing one."""
    import json  # noqa: PLC0415
    import math  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415
    raw = _env(environ).get(ENV_TENANT_LIMITS, "").strip()
    if not raw:
        return None
    try:
        cfg = json.loads(raw)
    except ValueError as e:
        raise ConfigError(f"{ENV_TENANT_LIMITS}: not valid JSON") from e
    entry = cfg.get(tenant) if isinstance(cfg, dict) else None
    if not isinstance(entry, dict) or "expires_at" not in entry:
        return None
    value = entry["expires_at"]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else 0.0
    if isinstance(value, str):
        try:
            when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        return when.timestamp() if when.tzinfo is not None else 0.0
    return 0.0


def tenant_expired(tenant: str, now: "float | None" = None, *, environ: "Optional[Mapping[str, str]]" = None) -> bool:
    until = tenant_expiry(tenant, environ=environ)
    return until is not None and (time.time() if now is None else now) >= until


def validate_config() -> None:
    """Raise ConfigError on a bad token env. Called when the routers are mounted so a bad config fails at startup."""
    tenant_tokens()
    approver_tokens()
    for t in tenant_tokens():
        tenant_limits(t)


def any_token_configured() -> bool:
    try:
        return bool(configured_token() or tenant_tokens() or approver_tokens())
    except ConfigError:
        return True      # misconfigured counts as configured: authenticate() will answer 503 with the reason


def reads_gated() -> bool:
    """Reads are gated BY DEFAULT. Only an explicit 0/false/no/off opts out (local demos on loopback only)."""
    return os.environ.get(ENV_GATE_READS, "").strip().lower() not in ("0", "false", "no", "off")


def credential_of(authorization: "str | None", control_token: "str | None" = None) -> str:
    """The caller credential presented on a request. A non-blank ``X-Control-Token`` IS the credential (the bare token, no scheme) and ``Authorization`` is then left to the identity
    layer: a wrong control header is never rescued by a correct Bearer, and a user's JWT is never read as a control credential. With no (or a blank) control header the legacy
    ``Authorization: Bearer <token>`` is the credential, so existing callers keep working."""
    if control_token is not None and control_token.strip():
        return control_token.strip()
    return bearer_of(authorization)


def resolve_caller(authorization: "str | None", control_token: "str | None" = None, *,
                   environ: "Optional[Mapping[str, str]]" = None) -> Caller:
    """Authenticate the caller credential (``X-Control-Token``, else ``Authorization: Bearer``) against the admin, tenant and approver tokens (constant-time, no early
    exit). 503 when no token is configured (or the config is invalid); 401 when missing/wrong. ``environ`` supplies the token tables and
    tenant limits instead of the process environment (see ``_env``)."""
    from fastapi import HTTPException  # noqa: PLC0415
    try:
        admin, tenants, approvers = configured_token(environ=environ), tenant_tokens(environ=environ), approver_tokens(environ=environ)
    except ConfigError as e:
        raise HTTPException(503, f"endpoints disabled: invalid token configuration ({e})")
    if not admin and not tenants and not approvers:
        raise HTTPException(503, f"endpoints are disabled: {ENV_TOKEN} (or {ENV_TENANT_TOKENS}) is not set. "
                                 "Set a long random secret and send 'Authorization: Bearer <token>'.")
    presented = credential_of(authorization, control_token)
    found: "Caller | None" = Caller(None, "admin") if token_matches(presented, admin) else None
    for tenant, tok in tenants.items():
        if token_matches(presented, tok) and found is None:
            found = Caller(tenant, "requester")
    for tenant, tok in approvers.items():
        if token_matches(presented, tok) and found is None:
            found = Caller(tenant, "approver")
    if found is None:
        raise HTTPException(401, "invalid or missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    if found.tenant is not None:
        # checked here and nowhere else: expired entries stay in the token tables, because other code asks "are there
        # approver tokens?" to switch separation of duty on, and expiry must never switch it off
        try:
            expired = tenant_expired(found.tenant, environ=environ)
        except ConfigError as e:
            raise HTTPException(503, f"endpoints disabled: invalid token configuration ({e})")
        if expired:
            raise HTTPException(401, "this credential has expired", headers={"WWW-Authenticate": "Bearer"})
    return found


def authorize_operator_invoke(authorization: "str | None", control_token: "str | None" = None, *, duplicated: bool = False) -> Caller:
    """Gate for an operator's ``POST /invoke``. Same credentials as the other control routes (admin or tenant token, in ``X-Control-Token`` or, for existing callers, ``Authorization: Bearer``;
    the user's identity token travels in ``Authorization`` and is never read here when ``X-Control-Token`` is present); an approver-only token is refused (403). With NO token configured it fails closed (503) unless
    ``AGENTIC_OS_OPERATOR_ALLOW_ANONYMOUS=1`` is set explicitly (local development only, never in production). Once any token is
    configured the flag is ignored and a valid bearer token is always required. The anonymous caller is marked ``anonymous=True``:
    it is not an authenticated identity and cannot, by itself, authorise a side effect."""
    from fastapi import HTTPException  # noqa: PLC0415
    if not any_token_configured():
        from .profile import is_production  # noqa: PLC0415
        if os.environ.get(ENV_OPERATOR_ANON, "").strip() == "1" and not is_production():
            # An UNAUTHENTICATED caller, never an identity: reads may run, a side-effecting call is refused unless an explicit, named test
            # policy accepts anonymous operators (operator_sdk / invoke_gate). Never honoured in production.
            return Caller(None, "admin", anonymous=True)
        raise HTTPException(503, f"operator /invoke is disabled: {ENV_TOKEN} (or {ENV_TENANT_TOKENS}) is not set. "
                                 "Set a long random secret and send 'Authorization: Bearer <token>'.")
    if duplicated:                           # BB-02: a repeated X-Control-Token or Authorization header is a request-smuggling signal: refuse it, whichever copy would have been valid
        raise HTTPException(401, "a credential header was sent more than once", headers={"WWW-Authenticate": "Bearer"})
    caller = resolve_caller(authorization, control_token)
    if control_token is not None and control_token.strip() and bearer_of(authorization) and bearer_of(authorization) != control_token.strip():
        try:
            resolve_caller(authorization)    # the Authorization header carries a DIFFERENT valid control credential: two callers claimed at once
        except HTTPException:
            pass                             # a user's identity token (not a control credential): the intended pairing
        else:
            raise HTTPException(401, "conflicting credentials: X-Control-Token and Authorization name different callers", headers={"WWW-Authenticate": "Bearer"})
    if caller.role == "approver":
        raise HTTPException(403, "approver credentials cannot invoke capabilities")
    return caller
