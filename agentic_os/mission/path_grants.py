"""The grants of missions created by an entry point that has no caller-supplied grants.

Some entry points turn a goal into a mission without a person naming grants: the agent gateway's
``missions.delegate_goal`` (``agent_gateway.mission_adapter``), inbound delegation from an external agent
(``agent_gateway.external.inbound``), and Sidekick (``mission.from_sidekick``). Each takes its grants from one
deployment setting, read here. The request never supplies them, and none of them is ever ``"*"``.

* ``gateway``: ``AGENTIC_OS_MISSION_GRANTS_GATEWAY``. Side effects allowed, each still gated. No default: refused.
* ``inbound``: ``AGENTIC_OS_MISSION_GRANTS_INBOUND``. Side effects allowed, each still gated. No default: refused.
* ``sidekick`` (a goal inferred from prose): ``AGENTIC_OS_MISSION_GRANTS_SIDEKICK``. Read-only, always. Without the
  setting, the read grant of a recognised goal kind (``SIDEKICK_READ_DEFAULTS``) when the runtime can resolve it, else refused.
* ``sidekick_confirmed`` (a Discovery-sealed intent): ``AGENTIC_OS_MISSION_GRANTS_SIDEKICK_CONFIRMED``, unless the caller
  passes grants. Side effects allowed, each still gated. No default: refused.

* A setting is a comma- or space-separated list of permission names. It is validated against the runtime's registry like
  any grant (``grants.validate``): an unknown or malformed name, or ``"*"``, refuses the request and names the setting.
* Side effects "allowed, gated": the mission may plan side-effecting capabilities its grants cover, and each still passes the runtime's
  approval and authority gates. "Read-only": a goal inferred from prose plans only read-only capabilities. The grants are cut
  to the permissions read-only capabilities require, and ``allowed_capabilities`` lists exactly those capabilities, so a
  writer that shares a permission with a reader is still not bound. Writes from Sidekick go through the confirmed-intent
  path (``sidekick_confirmed``).
* Without a usable setting the path refuses before a mission is recorded. It never creates a mission that can run nothing.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional, Tuple

from .grants import WILDCARD, InvalidGrants, known_permissions, permits, required_permissions, validate


class MissionGrantsNotConfigured(InvalidGrants):
    """The entry point has no usable grants: its setting is unset, invalid, or covers nothing the path may run. Nothing was
    created. ``public_code`` is the fixed code an external caller of the agent gateway receives."""

    public_code = "mission_grants_not_configured"

    def __init__(self, message: str, *, setting: str, path: str) -> None:
        super().__init__(message)
        self.setting = setting
        self.path = path


@dataclass(frozen=True)
class MissionPath:
    name: str
    setting: str
    read_only: bool
    defaults: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)   # goal kind -> grants used when the setting is unset


#: Sidekick's recognised goal kinds (``from_sidekick.recognize``) and the one read grant each may use by default. A default
#: applies only if a registered capability requires that permission, and only read-only capabilities are bound with it.
SIDEKICK_READ_DEFAULTS: Mapping[str, Tuple[str, ...]] = {
    "receivables": ("billing:read",),
    "deployment_inspection": ("infra:read",),
    "deal_investigation": ("crm:read",),
    "support_investigation": ("support:read",),
}

PATHS: Mapping[str, MissionPath] = {
    "gateway": MissionPath("gateway", "AGENTIC_OS_MISSION_GRANTS_GATEWAY", read_only=False),
    "inbound": MissionPath("inbound", "AGENTIC_OS_MISSION_GRANTS_INBOUND", read_only=False),
    "sidekick": MissionPath("sidekick", "AGENTIC_OS_MISSION_GRANTS_SIDEKICK", read_only=True, defaults=SIDEKICK_READ_DEFAULTS),
    "sidekick_confirmed": MissionPath("sidekick_confirmed", "AGENTIC_OS_MISSION_GRANTS_SIDEKICK_CONFIRMED", read_only=False),
}


def _not_configured(p: MissionPath, why: str) -> MissionGrantsNotConfigured:
    msg = (f"missions from the {p.name} path cannot be created: {why}. Set {p.setting} to the permission names its missions "
           "may use (comma-separated; never '*'). See docs/MISSION_EXECUTION.md#mission-grants.")
    logging.getLogger("agentic_os.mission.path_grants").warning(msg)      # never a silent refusal: the log names the setting
    return MissionGrantsNotConfigured(msg, setting=p.setting, path=p.name)


def grants_for(path: str, registry, *, kind: str = "", env: Optional[Mapping[str, str]] = None
               ) -> Tuple[list, Optional[list]]:
    """``(policy_refs, allowed_capabilities)`` for a mission created by ``path``. ``allowed_capabilities`` is None when the
    path may bind any capability its grants cover, else the read-only capabilities it may bind. Raises
    ``MissionGrantsNotConfigured`` when the path has no usable grants."""
    p = PATHS[path]
    e = os.environ if env is None else env
    raw = (e.get(p.setting) or "").strip()
    if registry is None or not callable(getattr(registry, "all", None)):
        raise _not_configured(p, "the mission runtime does not expose its capability registry, so no grant can be checked")
    if raw:
        names = [n for n in re.split(r"[\s,]+", raw) if n]
        if WILDCARD in names:
            raise _not_configured(p, f"{p.setting} contains '*', which is never a grant here")
        try:
            grants = validate(names, registry, require=True)
        except InvalidGrants as ex:
            raise _not_configured(p, f"{p.setting} is not valid for this runtime ({ex})") from ex
    else:
        known = known_permissions(registry)
        grants = [g for g in p.defaults.get(kind, ()) if g in known]
        if not grants:
            what = f"{p.setting} is not set" + (f" and goal kind {kind!r} has no default this runtime can resolve" if p.defaults else "")
            raise _not_configured(p, what)
    if not p.read_only:
        return grants, None
    readers = [c for c in registry.all() if not getattr(c, "side_effecting", False) and permits(c, grants)]
    needed = {perm for c in readers for perm in required_permissions(c)}
    grants = [g for g in grants if g in needed]
    if not grants or not readers:
        raise _not_configured(p, "its grants cover no read-only capability, and this path never runs a side-effecting one")
    return grants, sorted(c.name for c in readers)
