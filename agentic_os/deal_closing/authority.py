"""Action classes and explicit authority for the deal-closing plane.

Every action the deal-closing workflow can hand to the Mission Runtime belongs to exactly one
:class:`ActionClass`. A class decides two things, and neither has a default:

- the **grant** the caller must hold explicitly (``deal_closing:<class>``) for a step of that class to cross into
  a mission. There is no wildcard and no "no grants means everything": a missing, empty, wildcard or malformed
  grant list is refused;
- the **approval floor**, expressed in the mission runtime's existing ``approval:<scope>`` constraint vocabulary
  (see :meth:`agentic_os.mission.policy_decision.PolicyDecisionPlane._mission_policy_requires`). The floor is
  combined with the floor of the autonomy level; the stronger one wins.

    class                    grant                                 approval floor               unattended
    research                 deal_closing:research                 none (autonomy decides)      allowed
    drafting                 deal_closing:drafting                 none (autonomy decides)      allowed
    external_communication   deal_closing:external_communication   approval:side_effecting      never
    negotiation              deal_closing:negotiation              approval:side_effecting      never
    binding_commitment       deal_closing:binding_commitment       approval:all                 never

An intervention kind that has no class (including any kind added later without a classification) is refused,
never treated as the weakest class. ``NO_ACTION`` is not an action: it has no class and never crosses.

**What the runtime enforces.** Grants are only these five class tokens; free-text permissions are refused. The
mission's ``policy_refs`` are derived, never passed through: exactly the permissions of :data:`CLASS_PERMISSIONS`
for the classes the mission's steps carry. The runtime's stage-1 scoping (``PolicyScopedRegistry``) then lets
the planner see only capabilities whose every permission is in that set, so a capability can serve a
deal-closing mission only if it declares its class permission (``deal_closing:<class>``) and nothing outside it.
Because ``policy_refs`` hold a class's permission only when a step of that class is present, the mission's
approval constraint is always at least that class's floor. :func:`capability_problems` checks the declarations
a deal-closing mission could plan over; ``close_plan.submit_spec`` refuses to submit while any problem remains.

The classes are ordered (research < drafting < external communication < negotiation < binding commitment) so
that decomposition can be checked: a sub-step never carries a weaker class than the step it came from.
"""
from __future__ import annotations

import enum
import unicodedata
from dataclasses import dataclass
from typing import Any, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from .autonomy import ActionDisposition
from .blockers import InterventionKind

GRANT_PREFIX = "deal_closing:"


class AuthorityError(PermissionError):
    """A deal-closing handoff, retry, delegation or decomposition was refused for want of authority."""


class UnknownActionClass(AuthorityError):
    """An action whose class is not known. Refused: an unknown action is never treated as the weakest class."""


class ActionClass(enum.IntEnum):
    """What a deal-closing action does to the outside world, weakest to strongest."""
    RESEARCH = 0                  # reads and internal analysis; nothing is written outside our own records
    DRAFTING = 1                  # internal artifacts and internal notes; nothing leaves the organization
    EXTERNAL_COMMUNICATION = 2    # contacting the customer or a third party; no terms are offered
    NEGOTIATION = 3               # discussing or redlining terms; nothing offered is binding yet
    BINDING_COMMITMENT = 4        # pricing agreed, a quote or contract sent, signature: can bind the company

    @property
    def token(self) -> str:
        return self.name.lower()


class ApprovalScope(enum.IntEnum):
    """The mission runtime's approval constraints, ordered by how much they gate."""
    NONE = 0              # no mission-level approval token required by the class
    SIDE_EFFECTING = 1    # ``approval:side_effecting``: every side-effecting node waits for a human
    ALL = 2               # ``approval:all``: every node waits for a human; nothing runs unattended

    @property
    def constraint(self) -> Optional[str]:
        return {ApprovalScope.NONE: None, ApprovalScope.SIDE_EFFECTING: "approval:side_effecting",
                ApprovalScope.ALL: "approval:all"}[self]


@dataclass(frozen=True)
class ClassPolicy:
    action_class: ActionClass
    grant: str
    approval: ApprovalScope
    unattended: bool        # may an autonomy level / bounded automation run it without a human?


CLASS_POLICY: Mapping[ActionClass, ClassPolicy] = {
    c: ClassPolicy(c, GRANT_PREFIX + c.token, a, a is ApprovalScope.NONE)
    for c, a in (
        (ActionClass.RESEARCH, ApprovalScope.NONE),
        (ActionClass.DRAFTING, ApprovalScope.NONE),
        (ActionClass.EXTERNAL_COMMUNICATION, ApprovalScope.SIDE_EFFECTING),
        (ActionClass.NEGOTIATION, ApprovalScope.SIDE_EFFECTING),
        (ActionClass.BINDING_COMMITMENT, ApprovalScope.ALL),
    )
}

KNOWN_GRANTS = frozenset(p.grant for p in CLASS_POLICY.values())

#: The reviewed class -> capability-permission map. A deal-closing mission's ``policy_refs`` are exactly the union
#: of these sets for the classes its steps carry. Generic permissions (``crm:read``, ``billing:write``) are
#: deliberately absent: they say which system a capability touches, not what its effect is, so granting them
#: would let the planner choose a capability whose effect class is unknown. A capability that performs a
#: deal-closing action declares the permission of its class (and must not need anything outside the set).
CLASS_PERMISSIONS: Mapping[ActionClass, FrozenSet[str]] = {
    c: frozenset({GRANT_PREFIX + c.token}) for c in ActionClass
}
_PERMISSION_CLASS = {perm: c for c, perms in CLASS_PERMISSIONS.items() for perm in perms}

# Characters that read as, or are matched as, a glob by some consumer. Checked after NFKC (which already folds
# fullwidth and small-form asterisks to ``*``), so the lookalikes NFKC leaves alone are listed explicitly.
_WILDCARD_CHARS = frozenset("*?[]{}" "\u2217\u204e\u2731\u2732\u2733\u273a\u273b\u066d\u22c6\u2055\u26b9")

_K = InterventionKind
# Classified by the most consequential thing the action can do when executed. Anything that needs the buyer
# (a conversation, a confirmation, an agreed plan) is external communication at least.
_KIND_CLASS: Mapping[InterventionKind, ActionClass] = {
    _K.VERIFY_CLAIM: ActionClass.RESEARCH,
    _K.RESOLVE_CONFLICT: ActionClass.RESEARCH,
    _K.IDENTIFY_STAKEHOLDER: ActionClass.EXTERNAL_COMMUNICATION,  # in practice asks the buyer or champion
    _K.MAP_DECISION_PROCESS: ActionClass.EXTERNAL_COMMUNICATION,  # mapped with the buyer, not from our notes
    _K.ESCALATE: ActionClass.DRAFTING,                        # internal escalation
    _K.QUALIFY_DISCOVERY: ActionClass.EXTERNAL_COMMUNICATION,  # a discovery conversation with the buyer
    _K.CLARIFY_CRITERIA: ActionClass.EXTERNAL_COMMUNICATION,
    _K.PREPARE_MUTUAL_PLAN: ActionClass.EXTERNAL_COMMUNICATION,  # agreed with the buyer
    _K.ENGAGE_ECONOMIC_BUYER: ActionClass.EXTERNAL_COMMUNICATION,
    _K.STRENGTHEN_CHAMPION: ActionClass.EXTERNAL_COMMUNICATION,
    _K.COMPETITIVE_DIFFERENTIATION: ActionClass.EXTERNAL_COMMUNICATION,
    _K.REQUEST_TECHNICAL_VALIDATION: ActionClass.EXTERNAL_COMMUNICATION,
    _K.REQUEST_SECURITY_REVIEW: ActionClass.EXTERNAL_COMMUNICATION,
    _K.CONFIRM_BUDGET: ActionClass.EXTERNAL_COMMUNICATION,
    _K.ENGAGE_PROCUREMENT: ActionClass.NEGOTIATION,
    _K.FOLLOW_UP_QUOTE: ActionClass.NEGOTIATION,
    _K.ADVANCE_LEGAL_REVIEW: ActionClass.NEGOTIATION,
    _K.AGREE_PRICING: ActionClass.BINDING_COMMITMENT,
    _K.SEND_QUOTE: ActionClass.BINDING_COMMITMENT,              # a quote is an offer the buyer can accept
    _K.SEND_CONTRACT: ActionClass.BINDING_COMMITMENT,
    _K.ADVANCE_SIGNATURE: ActionClass.BINDING_COMMITMENT,
}


def _as_kind(kind: Any) -> InterventionKind:
    if isinstance(kind, InterventionKind):
        return kind
    try:
        return InterventionKind(kind)
    except (ValueError, TypeError):
        raise UnknownActionClass(f"unknown deal-closing action {kind!r}: refused") from None


def classify(kind: Any) -> ActionClass:
    """The one class of an intervention kind (enum member or its string value). Unknown kinds and NO_ACTION
    raise :class:`UnknownActionClass`."""
    k = _as_kind(kind)
    cls = _KIND_CLASS.get(k)
    if cls is None:
        raise UnknownActionClass(f"deal-closing action {k.value!r} has no action class: refused")
    return cls


def parse_class(value: Any) -> ActionClass:
    """An :class:`ActionClass` from itself or its token (``"binding_commitment"``). Anything else is refused."""
    if isinstance(value, ActionClass):
        return value
    if isinstance(value, str):
        for c in ActionClass:
            if c.token == value:
                return c
    raise UnknownActionClass(f"unknown action class {value!r}: refused")


def policy_for(action_class: ActionClass) -> ClassPolicy:
    return CLASS_POLICY[action_class]


def validate_grants(grants: Optional[Iterable[str]]) -> Tuple[str, ...]:
    """Check an explicit grant list and return it de-duplicated, in order. Only the five class tokens
    (``deal_closing:<class>``) are grants. Refused: ``None`` (no implicit authority), a bare string or a mapping,
    any entry that is not exactly a class token after NFKC normalisation and case folding (so padded, mixed-case,
    lookalike or zero-width variants are refused, not repaired), any glob character or lookalike asterisk, a bare
    ``deal_closing`` and any other permission string."""
    if grants is None:
        raise AuthorityError("explicit grants are required; there is no default authority")
    if isinstance(grants, (str, bytes, bytearray, Mapping)):
        raise AuthorityError("grants must be a list of deal_closing:<class> tokens")
    out = []
    for g in grants:
        if not isinstance(g, str) or not g:
            raise AuthorityError(f"invalid grant {g!r}")
        norm = unicodedata.normalize("NFKC", g).casefold()
        if any(ch in _WILDCARD_CHARS for ch in norm) or any(ch in _WILDCARD_CHARS for ch in g):
            raise AuthorityError(f"wildcard grant {g!r} is not accepted")
        if norm != g or any(unicodedata.category(ch) in ("Cf", "Cc", "Zs", "Zl", "Zp") for ch in g):
            raise AuthorityError(f"grant {g!r} is not in canonical form")
        if g not in KNOWN_GRANTS:
            raise AuthorityError(f"unknown grant {g!r}: grants are only {sorted(KNOWN_GRANTS)}")
        out.append(g)
    return tuple(dict.fromkeys(out))


def permissions_for(classes: Iterable[ActionClass]) -> Tuple[str, ...]:
    """The mission ``policy_refs`` for these classes: the union of :data:`CLASS_PERMISSIONS`, in class order."""
    present = set(classes)
    return tuple(p for c in ActionClass if c in present for p in sorted(CLASS_PERMISSIONS[c]))


def capability_class(cap: Any) -> Optional[ActionClass]:
    """The strongest action class a capability declares through its permissions, or None if it declares none."""
    found = [_PERMISSION_CLASS[p] for p in (getattr(cap, "permissions", None) or ()) if p in _PERMISSION_CLASS]
    return max(found) if found else None


def _compensation_read_backs(cap: Any) -> Tuple[str, ...]:
    """The read-backs (``verify``, ``preconditions``) a capability's compensation declares. An invalid declaration
    declares none (it is refused wherever it is bound)."""
    from ..mission.compensation import coerce  # noqa: PLC0415 — the kernel's own reading of a declaration
    try:
        cs = coerce(getattr(cap, "compensation", None))
    except (TypeError, ValueError):
        return ()
    return tuple(p for p in (cs.verify, cs.preconditions) if isinstance(p, str) and p) if cs is not None else ()


def _declared_undo(cap: Any) -> Optional[str]:
    from ..mission.compensation import declared_undo  # noqa: PLC0415
    try:
        return declared_undo(cap) or None
    except (TypeError, ValueError):
        return None


def _undo_read_backs(caps: Sequence[Any], refs: FrozenSet[str], bound: Iterable[str]) -> FrozenSet[str]:
    """The capabilities that may carry a side-effecting class permission without being side-effecting, in a
    mission with ``refs`` that binds ``bound``. Each is:

    - named as a ``verify`` or ``preconditions`` read-back by the compensation of a side-effecting capability whose
      every permission is in ``refs`` (one such a mission can bind, the bound capability included);
    - of that capability's class (``capability_problems`` looks only at a capability whose every permission is in
      ``refs``, so its permissions are then exactly that class's grant);
    - registry-declared read-only: the kernel's ``_declares_effect`` is false (no side effect, undo, compensation,
      ``irreversible``, ``mission_owned_temporary`` or writing concurrency mode), so the kernel's probe rule does
      not treat it as consequential;
    - neither a capability in ``bound`` nor any capability's undo."""
    from ..mission.runtime import _declares_effect  # noqa: PLC0415 — the kernel's own "registry-declared read-only"
    by_name = {getattr(c, "name", None): c for c in caps}
    excluded = {u for u in (_declared_undo(c) for c in caps) if u} | set(bound)
    out = set()
    for ref in caps:
        perms = list(getattr(ref, "permissions", None) or ())
        if not perms or not all(p in refs for p in perms) or not getattr(ref, "side_effecting", False):
            continue
        for name in _compensation_read_backs(ref):
            probe = by_name.get(name)
            if probe is not None and name not in excluded and capability_class(probe) is capability_class(ref) \
                    and not _declares_effect(probe):
                out.add(name)
    return frozenset(out)


def capability_problems(caps: Iterable[Any], policy_refs: Iterable[str], *,
                        bound: Optional[Iterable[str]] = None) -> List[str]:
    """Declaration problems among the capabilities a mission with ``policy_refs`` could plan over (those whose
    every permission is in ``policy_refs``, which includes any capability that declares no permission):

    - a side-effecting capability that declares no permission: stage-1 scoping cannot exclude it from any
      mission, so its effect class is unbounded;
    - a research capability that is side-effecting;
    - an external-communication, negotiation or binding capability that is not side-effecting (the
      ``approval:side_effecting`` floor would not stop it), except, when the mission's ``bound`` capabilities are
      given, a compensation read-back (:func:`_undo_read_backs`): read-only, named as ``verify`` or
      ``preconditions`` by the compensation of a side-effecting capability of its class, and neither bound nor
      an undo. It runs only through that compensation, under the grant the step already holds; as a bound
      capability, as an undo or unreferenced it is still a problem;
    - a binding-commitment capability that is not ``approval_required`` (read-backs included).
    """
    caps = list(caps)
    refs = frozenset(policy_refs)
    read_backs = _undo_read_backs(caps, refs, bound) if bound is not None else frozenset()
    out: List[str] = []
    for cap in caps:
        perms = list(getattr(cap, "permissions", None) or ())
        if not all(p in refs for p in perms):
            continue                                   # not plannable for this mission
        name = getattr(cap, "name", repr(cap))
        side = bool(getattr(cap, "side_effecting", False))
        cls = capability_class(cap)
        if cls is None:
            if side:
                out.append(f"{name}: side-effecting and declares no permission, so no deal-closing grant bounds it")
            continue
        if cls is ActionClass.RESEARCH and side:
            out.append(f"{name}: declares {cls.token} but is side-effecting")
        if cls >= ActionClass.EXTERNAL_COMMUNICATION and not side and name not in read_backs:
            out.append(f"{name}: declares {cls.token} but is not side-effecting")
        if cls is ActionClass.BINDING_COMMITMENT and not getattr(cap, "approval_required", False):
            out.append(f"{name}: declares {cls.token} but is not approval_required")
    return out


def approval_scope_of(constraints: Iterable[str]) -> ApprovalScope:
    """The strongest of ``approval:all`` / ``approval:side_effecting`` present. Narrower tokens
    (``approval:irreversible``, ``approval:cap:<name>``) do not meet a class floor."""
    scope = ApprovalScope.NONE
    if isinstance(constraints, (str, bytes)) or constraints is None:
        return scope
    for c in constraints:
        if c == "approval:all":
            return ApprovalScope.ALL
        if c == "approval:side_effecting":
            scope = ApprovalScope.SIDE_EFFECTING
    return scope


def gate_disposition(disp: Any, action_class: Optional[ActionClass]) -> Any:
    """Lower an EXECUTE disposition to REQUEST_APPROVAL when the class may never run unattended."""
    if action_class is not None and not policy_for(action_class).unattended \
            and disp is ActionDisposition.EXECUTE:
        return ActionDisposition.REQUEST_APPROVAL
    return disp


def check_step(step: Mapping[str, Any], grants: Sequence[str], constraints: Sequence[str]) -> ActionClass:
    """Check one mission-spec step: its kind is classified, its declared class is not weaker than its kind's,
    its class grant is held, and the mission's approval constraints meet the class floor. Returns the class."""
    kind_class = classify(step.get("kind"))
    declared = parse_class(step.get("action_class"))
    if declared < kind_class:
        raise AuthorityError(f"step {step.get('kind')!r} declared {declared.token}, weaker than its class "
                             f"{kind_class.token}")
    pol = policy_for(declared)
    if pol.grant not in grants:
        raise AuthorityError(f"step {step.get('kind')!r} ({declared.token}) needs the explicit grant "
                             f"{pol.grant!r}")
    if approval_scope_of(constraints) < pol.approval:
        raise AuthorityError(f"step {step.get('kind')!r} ({declared.token}) needs the mission constraint "
                             f"{pol.approval.constraint!r}")
    return declared


__all__ = [
    "GRANT_PREFIX", "KNOWN_GRANTS", "CLASS_PERMISSIONS", "permissions_for", "capability_class",
    "capability_problems", "AuthorityError", "UnknownActionClass", "ActionClass", "ApprovalScope",
    "ClassPolicy", "CLASS_POLICY", "classify", "parse_class", "policy_for", "validate_grants",
    "approval_scope_of", "gate_disposition", "check_step",
]
