"""Mission grants: the one rule that decides whether a mission's grants allow a capability to run.

A mission carries ``policy_refs``: the permission grants it runs under. Every place that asks "may this mission use this
capability" (stage-1 scoping in ``PolicyScopedRegistry``, the compiler, the verifier's policy stage, the risk scorer, and
the runtime check made immediately before each node is dispatched) calls :func:`permits`, so they cannot disagree.

The rule (fail closed):

1. **A grant is an exact permission name.** It is a non-empty string of letters, digits and ``_ . : - /``. A pattern
   (``crm:*``), whitespace, or a non-string is invalid. Matching is exact; nothing expands.
2. **Every capability requires at least one permission.** Its required permissions are the ones it declares in
   ``CapabilitySpec.permissions``. A capability that declares none requires ``capability:<its name>``, a scope that names
   that one capability and nothing else. A capability is therefore never runnable merely because it declares nothing.
3. **A capability runs only when every permission it requires is granted.** No grants, an empty list, or grants that do
   not name the capability's permissions authorise nothing.
4. **Unknown grants are invalid, not ignored.** When a mission is created (and when grants are added to it), each grant
   must be a permission some registered capability requires (rule 2 included). An unknown grant refuses the request.
5. **``"*"`` is not a grant** unless the deployment opts in with ``AGENTIC_OS_DEV_WILDCARD_GRANTS=1``, outside the
   production profile and outside a packaged build (``AGENTIC_OS_PACKAGED=1``: the desktop sidecar and the shipped images).
   Set there, it is a startup error (``MissionRuntime`` refuses to construct), and it is never honoured, whatever value
   it has. The desktop launcher never forwards it to the sidecar. The opt-in is for local development only: it is logged when the process honours it and recorded
   on every mission that uses it, and it is read again at each dispatch, so turning it off stops wildcard missions
   that are already running. It is never a default: no code path supplies ``"*"`` on anyone's behalf.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Iterable

WILDCARD = "*"
ENV_WILDCARD_OPT_IN = "AGENTIC_OS_DEV_WILDCARD_GRANTS"
IMPLICIT_SCOPE_PREFIX = "capability:"
_GRANT_RE = re.compile(r"[A-Za-z0-9_.:/-]{1,200}")   # used with fullmatch only: "$" would admit a trailing newline

_log = logging.getLogger("agentic_os.mission.grants")
_announced: "bool | str" = False        # True once the honoured opt-in is logged; "refused" once its refusal in production is


class InvalidGrants(ValueError):
    """The grants a caller asked for cannot be accepted (empty where grants are required, malformed, unknown, or a
    wildcard without the development opt-in). Nothing was created or changed."""


def _forbidden_here() -> "str | None":
    """Why the opt-in may not be honoured in this process (production profile, packaged build, unreadable profile), or None."""
    from .profile import ProfileError, is_production, packaged  # noqa: PLC0415
    if packaged():
        return "this is a packaged build (AGENTIC_OS_PACKAGED)"
    try:
        if is_production():
            return "the production profile is selected"
    except ProfileError:
        return "the profile cannot be read"     # an unreadable profile is not permission to widen anything
    return None


def refuse_wildcard_opt_in_where_forbidden() -> None:
    """Startup check: raise ``ProfileError`` (and log it) when ``AGENTIC_OS_DEV_WILDCARD_GRANTS`` is set to any value in the
    production profile or a packaged build. The opt-in is for a developer's source checkout; there it is a configuration
    error to correct, not a switch to ignore quietly."""
    if ENV_WILDCARD_OPT_IN not in os.environ:
        return
    why = _forbidden_here()
    if why:
        from .profile import ProfileError  # noqa: PLC0415
        msg = (f"{ENV_WILDCARD_OPT_IN} is set, and {why}: the development wildcard grant is never allowed here. "
               f"Unset {ENV_WILDCARD_OPT_IN} and give each mission explicit policy_refs.")
        _log.error(msg)
        raise ProfileError(msg)


def wildcard_opt_in() -> bool:
    """True only when ``AGENTIC_OS_DEV_WILDCARD_GRANTS=1`` is set AND the process is neither in the production profile nor a
    packaged build. Logged (once per process) whenever it is honoured, and loudly when it is set but refused."""
    global _announced
    if os.environ.get(ENV_WILDCARD_OPT_IN, "") != "1":          # exactly "1": no whitespace, no other truthy spelling
        return False
    why = _forbidden_here()
    if why:
        if _announced != "refused":
            _announced = "refused"
            _log.error("%s=1 is set but ignored: %s, and the wildcard grant is never honoured there",
                       ENV_WILDCARD_OPT_IN, why)
        return False
    if _announced is not True:
        _announced = True
        _log.warning("%s=1: missions granted '*' may run every registered capability. Development only; "
                     "never set this in a deployment that acts on real systems.", ENV_WILDCARD_OPT_IN)
    return True


def required_permissions(cap) -> list[str]:
    """What a capability requires: its declared permissions, or ``capability:<name>`` when it declares none."""
    declared = [p for p in (getattr(cap, "permissions", None) or []) if isinstance(p, str) and p]
    return declared or [IMPLICIT_SCOPE_PREFIX + str(getattr(cap, "name", ""))]


def grant_set(grants: "Iterable[str] | None") -> set[str]:
    """The usable grants: well-formed strings only. A malformed entry authorises nothing."""
    return {g for g in (grants or ()) if isinstance(g, str) and (g == WILDCARD or _GRANT_RE.fullmatch(g))}


def permits(cap, grants: "Iterable[str] | None") -> bool:
    """May a mission holding ``grants`` run ``cap``? False for a missing capability, for no grants, and for ``"*"``
    unless the development opt-in is on."""
    if cap is None:
        return False
    granted = grant_set(grants)
    if WILDCARD in granted:
        if wildcard_opt_in():
            return True
        granted.discard(WILDCARD)               # without the opt-in '*' is no grant at all, not even for a declared '*'
    if not granted:
        return False
    return all(p in granted for p in required_permissions(cap))


def missing(cap, grants: "Iterable[str] | None") -> list[str]:
    """The required permissions ``grants`` does not cover (for error messages)."""
    granted = grant_set(grants)
    return [p for p in required_permissions(cap) if p not in granted] if cap is not None else ["<unknown capability>"]


def known_permissions(registry) -> set[str]:
    """Every permission a registered capability requires (rule 2 included): the vocabulary of valid grants."""
    all_ = getattr(registry, "all", None)
    if not callable(all_):
        raise InvalidGrants("grants cannot be resolved: the capability registry does not list its capabilities")
    out: set[str] = set()
    for cap in all_():
        # a declared '*' or a malformed name is not a grantable permission: the capability stays unrunnable
        out.update(p for p in required_permissions(cap) if p != WILDCARD and _GRANT_RE.fullmatch(p))
    return out


def validate(grants, registry, *, require: bool = True) -> list[str]:
    """Check grants a caller asked for and return them (deduplicated, order kept). Raises :class:`InvalidGrants` when
    ``require`` and there are none, when any is not a well-formed string, when ``"*"`` is asked for without the
    development opt-in, and when any names a permission no registered capability requires."""
    if grants is None:
        grants = []
    if isinstance(grants, (str, bytes)) or not isinstance(grants, (list, tuple, set, frozenset)):
        raise InvalidGrants("grants must be a list of permission names")
    out: list[str] = []
    bad: list[str] = []
    for g in grants:
        if not isinstance(g, str) or not (g == WILDCARD or _GRANT_RE.fullmatch(g)):
            bad.append(repr(g))
        elif g not in out:
            out.append(g)
    if bad:
        raise InvalidGrants(f"malformed grant(s) {bad}: a grant is an exact permission name, not a pattern")
    if not out:
        if require:
            raise InvalidGrants("no grants: a mission must name the permissions it runs under "
                                "(every capability requires at least one; see docs/MISSION_EXECUTION.md#mission-grants)")
        return out                              # nothing to resolve; such a mission runs nothing
    if WILDCARD in out:
        if not wildcard_opt_in():
            raise InvalidGrants(f"the wildcard grant '*' is refused; name the permissions instead "
                                f"({ENV_WILDCARD_OPT_IN}=1 enables it for local development only)")
        if len(out) > 1:
            raise InvalidGrants("wildcard_combined: '*' cannot be combined with other grants")
        return out
    known = known_permissions(registry)
    unknown = [g for g in out if g not in known]
    if unknown:
        raise InvalidGrants(f"unknown grant(s) {unknown}: no registered capability requires them")
    return out
