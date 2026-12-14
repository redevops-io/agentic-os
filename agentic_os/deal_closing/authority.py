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

The classes are ordered (research < drafting < external communication < negotiation < binding commitment) so
that decomposition can be checked: a sub-step never carries a weaker class than the step it came from.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence, Tuple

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

_K = InterventionKind
# Classified by the most consequential thing the action can do when executed. Anything that needs the buyer
# (a conversation, a confirmation, an agreed plan) is external communication at least.
_KIND_CLASS: Mapping[InterventionKind, ActionClass] = {
    _K.VERIFY_CLAIM: ActionClass.RESEARCH,
    _K.RESOLVE_CONFLICT: ActionClass.RESEARCH,
    _K.IDENTIFY_STAKEHOLDER: ActionClass.RESEARCH,
    _K.MAP_DECISION_PROCESS: ActionClass.DRAFTING,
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
    """Check an explicit grant list and return it de-duplicated, in order. Refused: ``None`` (no implicit
    authority), a bare string, any wildcard, an empty or non-string entry, and an unknown ``deal_closing:`` token.
    Other permission strings (for example ``crm:read``) pass through to the mission's ``policy_refs``."""
    if grants is None:
        raise AuthorityError("explicit grants are required; there is no default authority")
    if isinstance(grants, (str, bytes)):
        raise AuthorityError("grants must be a list of grant strings, not a single string")
    out = []
    for g in grants:
        if not isinstance(g, str) or not g.strip() or g != g.strip():
            raise AuthorityError(f"invalid grant {g!r}")
        if "*" in g:
            raise AuthorityError(f"wildcard grant {g!r} is not accepted")
        if g.startswith(GRANT_PREFIX) and g not in KNOWN_GRANTS:
            raise AuthorityError(f"unknown deal-closing grant {g!r}")
        out.append(g)
    return tuple(dict.fromkeys(out))


def approval_scope_of(constraints: Iterable[str]) -> ApprovalScope:
    """The strongest of ``approval:all`` / ``approval:side_effecting`` present. Narrower tokens
    (``approval:irreversible``, ``approval:cap:<name>``) do not meet a class floor."""
    scope = ApprovalScope.NONE
    for c in constraints or ():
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
    "GRANT_PREFIX", "KNOWN_GRANTS", "AuthorityError", "UnknownActionClass", "ActionClass", "ApprovalScope",
    "ClassPolicy", "CLASS_POLICY", "classify", "parse_class", "policy_for", "validate_grants",
    "approval_scope_of", "gate_disposition", "check_step",
]
