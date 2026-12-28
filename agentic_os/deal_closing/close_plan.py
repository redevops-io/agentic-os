"""Close Plan compiler + Mission-DAG handoff (Phase 4, plan §14).

Pulls the whole chain together: a deal's verified condition states → methodology readiness → blockers →
hypotheses → scored candidate actions → an ordered, dependency-aware **Close Plan**, each step dispositioned by
the deployment's autonomy level. The plan is then compiled into a serializable Mission spec and handed to the
Mission Runtime — reusing the existing compile-to-mission seam (:mod:`agentic_os.mission.compiler`,
``discovery.mission_bridge``) rather than inventing an executor. The runtime is an injected Protocol so this
public module runs standalone (spec-only) with no enterprise dependency.

Nothing here decides to ACT on its own: a step's disposition comes from the autonomy level + the action's risk
tier + its action class (:mod:`agentic_os.deal_closing.authority`), and the mission spec carries the
approval-constraint tokens the runtime enforces.

Authority is never implicit. A handoff needs an explicit grant (``deal_closing:<class>``) for the class of every
step it carries (no wildcard, no free-text permission, no "no grants means everything"), and the mission
constraints are at least the floor of every class present: a binding commitment always carries ``approval:all``.
Retries (:func:`retry_spec`), delegation (:func:`delegate_spec`) and decomposition (:func:`decompose_step`) derive
a child spec that holds at most the parent's grants and budget and at least the parent's approval constraints; a
decomposed sub-step keeps at least the class of the step it came from.

What reaches the runtime is bounded by what the runtime itself enforces: :func:`submit_spec` creates one mission
per step, bound to exactly one declared capability and restricted to it (and its undo) by the runtime's
``allowed_capabilities``, at every dispatch, forks included; with ``policy_refs`` = that step class's permissions
(:data:`~agentic_os.deal_closing.authority.CLASS_PERMISSIONS`) and the spec's approval constraints (at least the
strongest class floor present). A runtime without ``allowed_capabilities`` is refused. A step's mission is created
only once every step it depends on has SUCCEEDED (:func:`advance_spec`). The submission record is read back from
the runtime's own mission log each time, so across runtime objects sharing a store and across restarts it keeps
the same steps from being submitted twice, a step that succeeded or is still in flight from running again, and
the missions of a spec, its retries and its derived specs from exceeding the original spec's budget.

Threat model: grants are asserted by the caller (there is no principal ceiling here), so these rules constrain a
caller that is handed a spec, not one that can mint a new one. What bounds side effects for any caller is the
runtime: the class permission scoping, ``allowed_capabilities`` and the approval floors.
"""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import math
import re
import threading
import weakref
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from ..integrations.business.contracts import BusinessObject, Provenance
from ..priority_engine import Action, PriorityPolicy
from .authority import (
    CLASS_PERMISSIONS, ActionClass, ApprovalScope, AuthorityError, approval_scope_of, capability_class, capability_problems,
    check_step, classify, gate_disposition, parse_class, permissions_for, policy_for, validate_grants,
)
from .autonomy import ActionDisposition, AutonomyLevel, disposition
from .blockers import InterventionKind
from .blockers import infer_blockers
from .candidates import CandidateAction, ScoredAction, best_action, candidates_from_hypothesis
from .conditions import ConditionState
from .contracts import Deal
from .hypotheses import plan_hypotheses
from .methodology import ClosingMethodology, assess_methodology


@dataclass(frozen=True)
class PlannedStep:
    """One action in the close plan, with its disposition under the current autonomy level."""
    action: CandidateAction
    disposition: ActionDisposition
    priority_total: float
    rationale: str
    depends_on: Tuple[str, ...] = ()          # target conditions of prerequisite steps
    action_class: Optional[ActionClass] = None   # None only for NO_ACTION, which never crosses


@dataclass(frozen=True)
class DealClosePlan(BusinessObject):
    """An ordered, dependency-aware plan to move a deal toward close, derived from VERIFIED state."""
    KIND = "deal_closing.close_plan"
    deal_ref: str = ""
    methodology: str = ""
    derived_stage: str = ""
    autonomy: AutonomyLevel = AutonomyLevel.RECOMMEND
    steps: Tuple[PlannedStep, ...] = ()
    blocking_conditions: Tuple[str, ...] = ()
    verification_conditions: Tuple[str, ...] = ()
    ready_to_close: bool = False

    def steps_requiring_approval(self) -> Tuple[PlannedStep, ...]:
        return tuple(s for s in self.steps if s.disposition is ActionDisposition.REQUEST_APPROVAL)

    def executable_steps(self) -> Tuple[PlannedStep, ...]:
        return tuple(s for s in self.steps if s.disposition is ActionDisposition.EXECUTE)


def compile_close_plan(deal: Deal, methodology: ClosingMethodology, states: Mapping[str, ConditionState], *,
                       autonomy: AutonomyLevel = AutonomyLevel.RECOMMEND,
                       policy: Optional[PriorityPolicy] = None,
                       deal_value_cents: Optional[int] = None,
                       provider: str = "deal_closing") -> DealClosePlan:
    """Compile a deal + methodology + verified states into a dispositioned, ordered Close Plan. One best action
    per blocker (the one that beats do-nothing, else NO_ACTION); steps ordered by the methodology dependency
    graph (a step targeting a condition that depends on another step's target comes after it)."""
    deal_ref = deal.opportunity_ref or deal.account_ref or ""
    value = deal_value_cents if deal_value_cents is not None else deal.reported_amount_cents
    readiness = assess_methodology(methodology, states)
    blockers = infer_blockers(methodology, readiness, states, deal_ref=deal_ref, provider=provider)
    hyps = plan_hypotheses(blockers, provider=provider)

    steps: List[PlannedStep] = []
    for hyp in hyps:
        actions = candidates_from_hypothesis(hyp, deal_value_cents=value)
        chosen: ScoredAction = best_action(actions, policy=policy)
        cls = None if chosen.action.kind is InterventionKind.NO_ACTION else classify(chosen.action.kind)
        # the class floor wins over the autonomy level: a class that needs a human never auto-executes, even if
        # a caller lowered the action's risk tier with ``required_authority``
        disp = gate_disposition(disposition(autonomy, chosen.action.authority()), cls)
        rationale = chosen.decision.rationale
        if chosen.decision.action is Action.ABSTAIN:
            rationale = "no action beats doing nothing yet — " + rationale
        steps.append(PlannedStep(action=chosen.action, disposition=disp,
                                 priority_total=round(chosen.total, 4), rationale=rationale, action_class=cls))

    steps = _order_by_dependencies(steps, methodology)
    verification = tuple(dict.fromkeys(s.action.verification_condition for s in steps
                                       if s.action.verification_condition))
    return DealClosePlan(
        prov=Provenance(provider=provider),
        deal_ref=deal_ref, methodology=methodology.name, derived_stage=readiness.derived_stage,
        autonomy=autonomy, steps=tuple(steps), blocking_conditions=readiness.blocking_conditions,
        verification_conditions=verification, ready_to_close=readiness.ready_to_close)


def _order_by_dependencies(steps: List[PlannedStep], methodology: ClosingMethodology) -> List[PlannedStep]:
    """Order steps so that a step whose target condition depends (per the methodology) on another step's target
    comes after it. Stable topological-ish ordering; priority breaks ties. Also records ``depends_on``."""
    target_to_step = {s.action.target_condition: s for s in steps}
    enriched: List[PlannedStep] = []
    for s in steps:
        spec = methodology.spec(s.action.target_condition)
        deps = tuple(d for d in (spec.depends_on if spec else ()) if d in target_to_step)
        enriched.append(replace(s, depends_on=deps))

    ordered: List[PlannedStep] = []
    placed: set[str] = set()
    remaining = sorted(enriched, key=lambda x: x.priority_total, reverse=True)
    # greedily place steps whose deps are already placed; break cycles by priority
    while remaining:
        progress = False
        for s in list(remaining):
            if all(d in placed for d in s.depends_on):
                ordered.append(s)
                placed.add(s.action.target_condition)
                remaining.remove(s)
                progress = True
        if not progress:                      # dependency not among steps or a cycle — place best next
            s = remaining.pop(0)
            ordered.append(s)
            placed.add(s.action.target_condition)
    return ordered


# ── Mission-DAG handoff (mirrors discovery.mission_bridge) ──────────────────────────────────────────
#: The template name every deal-closing mission is recorded under. Planning does not depend on it: each mission is
#: bound to one explicit capability (``bind_selected``), so the goal text is never matched to a kernel template.
MISSION_TEMPLATE = "deal_closing"

_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}")


class _FrozenStep(dict):
    """A read-only step mapping: the spec is frozen, and so are its steps."""

    def _read_only(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("a mission-spec step is read-only")

    __setitem__ = __delitem__ = __ior__ = _read_only            # type: ignore[assignment]
    clear = pop = popitem = setdefault = update = _read_only   # type: ignore[assignment]

    def __reduce__(self):
        return (_FrozenStep, (dict(self),))


def _tuple(value: Any) -> Any:
    return tuple(value) if isinstance(value, (list, tuple)) else value


@dataclass(frozen=True)
class ClosePlanMissionSpec:
    """The serializable handoff from the Close Plan to the Mission Runtime.

    ``grants`` are the explicit class tokens the caller holds; ``policy_refs`` are DERIVED from the step classes
    (never caller text) and are what the runtime scopes capabilities by; ``constraints`` are the approval tokens
    the runtime enforces; ``steps`` list each crossing action with its target, verification, action class,
    required grant and class approval floor. ``lineage`` records how a derived spec was made (``retry``,
    ``delegate:<agent>``, ``decompose:<i>``); ``root`` is the digest of the original spec's deal and steps, and a
    derived spec carries the original itself in ``origin`` (checked against ``root``). Each step carries
    ``depends_on``: the indices of earlier steps that must have SUCCEEDED before its mission is created. Lists
    given to the constructor are stored as tuples and steps as read-only mappings; :func:`validate_spec` checks
    every rule again."""
    goal: str
    deal_ref: str
    constraints: Tuple[str, ...] = ()
    steps: Tuple[Mapping[str, Any], ...] = ()
    policy_refs: Tuple[str, ...] = ()
    grants: Tuple[str, ...] = ()
    budget_usd: float = 5.0
    autonomy: str = ""
    delegate: str = ""
    attempt: int = 1
    lineage: Tuple[str, ...] = ()
    root: str = ""          # digest of the original spec's deal and steps; every spec derived from it shares it
    origin: Optional["ClosePlanMissionSpec"] = None    # the original spec, on a derived spec only

    def __post_init__(self) -> None:
        for name in ("constraints", "policy_refs", "grants", "lineage"):
            object.__setattr__(self, name, _tuple(getattr(self, name)))
        steps = _tuple(self.steps)
        if isinstance(steps, tuple):
            steps = tuple(_FrozenStep(st) if isinstance(st, Mapping) else st for st in steps)
        object.__setattr__(self, "steps", steps)


class MissionRuntimeLike(Protocol):
    registry: Any          # the capability registry the runtime plans over (``all()``, ``get(name)``)
    store: Any             # the mission event log (``mission_ids()``)
    repo: Any              # the mission record over the log (``created(id)``, ``state(id)``)

    def create_mission(self, goal: str, *, constraints: list | None = ...,
                       policy_refs: list | None = ..., budget: Any | None = ...,
                       template: str | None = ..., inputs: dict | None = ...,
                       selected_capability: str = ..., bind_selected: bool = ...,
                       allowed_capabilities: list | None = ...) -> Any: ...
    def cancel_mission(self, mission_id: str, reason: str = "") -> Any: ...
    def run(self, mission_id: str) -> Any: ...


def _autonomy_scope(autonomy: AutonomyLevel) -> ApprovalScope:
    """Approval floor of the autonomy level: below APPROVAL_GATED nothing auto-runs; from APPROVAL_GATED up any
    side-effecting node stops for approval (even POLICY_AUTHORIZED: consequential writes gate)."""
    return ApprovalScope.SIDE_EFFECTING if autonomy >= AutonomyLevel.APPROVAL_GATED else ApprovalScope.ALL


def _constraints_for(base: Iterable[str], classes: Iterable[ActionClass],
                     floor: ApprovalScope = ApprovalScope.NONE) -> Tuple[str, ...]:
    """``base`` plus the strongest approval token any class (or ``floor``) requires. Never removes a token."""
    need = max([floor, *(policy_for(c).approval for c in classes)])
    out = list(base)
    if need > approval_scope_of(out) and need.constraint is not None:
        out.append(need.constraint)
    return tuple(dict.fromkeys(out))


def _step_dict(kind: str, target: str, cls: ActionClass, *, authority: str = "", disposition_: str = "",
               verify: str = "", **extra: Any) -> dict:
    pol = policy_for(cls)
    return {"kind": kind, "target": target, "authority": authority, "disposition": disposition_,
            "verify": verify, "action_class": cls.token, "required_grant": pol.grant,
            "approval": pol.approval.constraint or "none", **extra}


def _check_budget(value: Any) -> float:
    """A budget is a finite number above zero. Zero is refused: the runtime reads a zero budget as "no cap"."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise AuthorityError(f"budget must be a finite number above zero, not {value!r}")
    return float(value)


_ROOT = re.compile(r"dcs_[0-9a-f]{24}")


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()[:24]


def _root_of(deal_ref: str, steps: Sequence[Mapping[str, Any]]) -> str:
    """The identity of an original spec: its deal and its steps (kind, target, class, order). Budget, goal text
    and grants are not part of it, so the same steps for the same deal are the same spec."""
    return "dcs_" + _digest({"deal": deal_ref,
                             "steps": [[st.get("kind"), st.get("target"), st.get("action_class"),
                                        list(st.get("depends_on", ()))] for st in steps]})


def _key(st: Mapping[str, Any]) -> Tuple[str, str]:
    return (str(st.get("kind", "")), str(st.get("target", "")))


def _closure(steps: Sequence[Mapping[str, Any]], deps: Sequence[Tuple[int, ...]]) -> List[set]:
    out: List[set] = []
    for i in range(len(steps)):
        acc: set = set()
        for d in deps[i]:
            acc |= {d} | out[d]
        out.append(acc)
    return out


def _check_derivation(origin: "ClosePlanMissionSpec", *, deal_ref: str, goal: str, autonomy: str,
                      grants: Sequence[str], constraints: Sequence[str], budget: float,
                      steps: Sequence[Mapping[str, Any]], deps: Sequence[Tuple[int, ...]]) -> None:
    """A derived spec may narrow its original, never widen or reorder it: same deal, goal and autonomy; grants,
    budget and steps' targets within the original's; approval and every step's class at least the original's; and
    every prerequisite the original gives a step (or, for a sub-step, the step it decomposes) still ordered
    before it, either as the same step or as every step that now covers that step's target."""
    if (deal_ref, goal, autonomy) != (origin.deal_ref, origin.goal, origin.autonomy):
        raise AuthorityError("a derived spec must keep its original's deal, goal and autonomy")
    extra = [g for g in grants if g not in origin.grants]
    if extra:
        raise AuthorityError(f"a derived spec cannot hold grants its original does not: {extra}")
    if budget > origin.budget_usd:
        raise AuthorityError(f"a derived spec cannot have a larger budget ({budget}) than its original "
                             f"({origin.budget_usd})")
    if approval_scope_of(constraints) < approval_scope_of(origin.constraints):
        raise AuthorityError("a derived spec cannot drop its original's approval constraints")
    o_index = {_key(st): i for i, st in enumerate(origin.steps)}
    o_class = {_key(st): parse_class(st["action_class"]) for st in origin.steps}
    o_deps = {_key(st): {_key(origin.steps[d]) for d in st.get("depends_on", ())} for st in origin.steps}
    by_target: Dict[str, List[Tuple[str, str]]] = {}
    for st in origin.steps:
        by_target.setdefault(str(st.get("target", "")), []).append(_key(st))
    c_index = {_key(st): i for i, st in enumerate(steps)}
    closure = _closure(steps, deps)
    for j, st in enumerate(steps):
        key, target, cls = _key(st), str(st.get("target", "")), parse_class(st["action_class"])
        if target not in by_target:
            raise AuthorityError(f"step {j} targets {target!r}, which its original does not")
        if key in o_index:
            floor, required = o_class[key], o_deps[key]
        else:                                   # a sub-step: it stands for the original steps of its target
            floor = max(o_class[k] for k in by_target[target])
            required = set().union(*(o_deps[k] for k in by_target[target])) - set(by_target[target])
        if cls < floor:
            raise AuthorityError(f"step {j} ({key[0]}) cannot be weaker than {floor.token}, as in its original")
        for req in required:
            if req in c_index:
                ok = c_index[req] in closure[j]
            else:
                cover = [i for i, other in enumerate(steps) if str(other.get("target", "")) == req[1] and i != j]
                ok = bool(cover) and all(i in closure[j] for i in cover)
            if not ok:
                raise AuthorityError(f"step {j} ({key[0]}) must still come after {req[0]} on {req[1]!r}, as in its "
                                     "original")


def _check_depends_on(steps: Sequence[Mapping[str, Any]]) -> Tuple[Tuple[int, ...], ...]:
    out = []
    for i, st in enumerate(steps):
        deps = st.get("depends_on", ())
        if not isinstance(deps, (list, tuple)) or any(isinstance(d, bool) or not isinstance(d, int)
                                                       or not 0 <= d < i for d in deps):
            raise AuthorityError(f"step {i}: depends_on must list earlier step indices, not {deps!r}")
        out.append(tuple(sorted(set(deps))))
    return tuple(out)


def _check_agent(name: Any) -> str:
    if not isinstance(name, str) or not _AGENT_NAME.fullmatch(name):
        raise AuthorityError(f"delegation needs a named agent ([A-Za-z0-9._@-], no padding), not {name!r}")
    return name


def validate_spec(spec: ClosePlanMissionSpec) -> ClosePlanMissionSpec:
    """Re-check every authority rule of a spec and return a canonical copy built from the checked values:

    - grants are explicit class tokens (no wildcard, no free text);
    - every step is classified (unknown refused), not declared weaker than its kind, and its class granted;
    - the approval constraints are approval tokens and meet every step's class floor and the autonomy floor;
    - ``policy_refs`` are exactly the permissions derived from the step classes;
    - the budget is finite and above zero; a delegate is a well-formed agent name;
    - every ``depends_on`` lists earlier steps only (so the order is acyclic), and no two steps share a kind and
      target;
    - an original spec's root is the digest of its deal and steps; a derived spec (a lineage) carries its
      original in ``origin``, shares its root and narrows it (see :func:`_check_derivation`).

    Callers must use the returned spec, not the one passed in."""
    if type(spec) is not ClosePlanMissionSpec:
        raise AuthorityError("only a ClosePlanMissionSpec (not a subclass or look-alike) is accepted")
    if not isinstance(spec.goal, str) or not spec.goal.strip() or not isinstance(spec.deal_ref, str):
        raise AuthorityError("a spec needs a goal and a deal reference")
    grants = validate_grants(spec.grants)
    constraints = spec.constraints
    if not isinstance(constraints, tuple) or any(not isinstance(c, str) or not c.startswith("approval:")
                                                 for c in constraints):
        raise AuthorityError(f"constraints must be approval tokens, not {constraints!r}")
    if not isinstance(spec.autonomy, str) or spec.autonomy not in AutonomyLevel.__members__:
        raise AuthorityError(f"unknown autonomy level {spec.autonomy!r}")
    autonomy = AutonomyLevel[spec.autonomy]
    budget = _check_budget(spec.budget_usd)
    if not isinstance(spec.steps, tuple) or any(not isinstance(st, Mapping) for st in spec.steps):
        raise AuthorityError("steps must be a tuple of mappings")
    classes = [check_step(st, grants, constraints) for st in spec.steps]
    if approval_scope_of(constraints) < _autonomy_scope(autonomy):
        raise AuthorityError(f"autonomy {autonomy.name} needs at least {_autonomy_scope(autonomy).constraint!r}")
    policy_refs = permissions_for(classes)
    if spec.policy_refs != policy_refs:
        raise AuthorityError(f"policy_refs must be exactly the permissions of the step classes {list(policy_refs)}, "
                             f"not {spec.policy_refs!r}")
    if spec.delegate:
        _check_agent(spec.delegate)
    if isinstance(spec.attempt, bool) or not isinstance(spec.attempt, int) or spec.attempt < 1:
        raise AuthorityError(f"invalid attempt {spec.attempt!r}")
    if not isinstance(spec.lineage, tuple) or any(not isinstance(x, str) for x in spec.lineage):
        raise AuthorityError("invalid lineage")
    deps = _check_depends_on(spec.steps)
    if not isinstance(spec.root, str) or not _ROOT.fullmatch(spec.root):
        raise AuthorityError(f"invalid spec root {spec.root!r}; build specs with to_mission_spec")
    steps = tuple({**dict(st), "depends_on": d} for st, d in zip(spec.steps, deps))
    keys = [_key(st) for st in steps]
    if len(set(keys)) != len(keys):
        raise AuthorityError("two steps of a spec cannot share a kind and target")
    origin = None
    if spec.origin is None:
        if spec.attempt != 1 or spec.lineage:
            raise AuthorityError("a derived spec must carry its original (origin); build it with retry_spec, "
                                 "delegate_spec or decompose_step")
        if spec.root != _root_of(spec.deal_ref, steps):
            raise AuthorityError("an original spec's root must be the digest of its deal and steps; build specs "
                                 "with to_mission_spec")
    else:
        if not spec.lineage:
            raise AuthorityError("a spec with an origin needs a lineage")
        origin = validate_spec(spec.origin)
        if origin.origin is not None or spec.root != origin.root:
            raise AuthorityError("a derived spec's origin must be the original spec of its root")
        _check_derivation(origin, deal_ref=spec.deal_ref, goal=spec.goal, autonomy=autonomy.name, grants=grants,
                          constraints=constraints, budget=budget, steps=steps, deps=deps)
    return ClosePlanMissionSpec(goal=spec.goal, deal_ref=spec.deal_ref, constraints=constraints, steps=steps,
                                policy_refs=policy_refs, grants=grants, budget_usd=budget, autonomy=autonomy.name,
                                delegate=spec.delegate, attempt=spec.attempt, lineage=spec.lineage, root=spec.root,
                                origin=origin)


def to_mission_spec(plan: DealClosePlan, *, grants: Optional[Sequence[str]],
                    budget_usd: float = 5.0) -> ClosePlanMissionSpec:
    """Translate a Close Plan into a Mission spec. Only PREPARE/REQUEST_APPROVAL/EXECUTE steps cross (RECORD and
    RECOMMEND never create mission work, NO_ACTION never crosses). ``grants`` is required and explicit: every
    crossing step needs its class grant (``deal_closing:<class>``) or the whole handoff is refused. ``policy_refs``
    are derived from the crossing classes; approval constraints are the stronger of the autonomy level's floor and
    every crossing class's floor."""
    granted = validate_grants(grants)
    crossing = [s for s in plan.steps
                if s.action.kind is not InterventionKind.NO_ACTION
                and s.disposition in (ActionDisposition.PREPARE, ActionDisposition.REQUEST_APPROVAL,
                                      ActionDisposition.EXECUTE)]
    steps = []
    first_index: Dict[str, int] = {}
    for s in crossing:
        cls = classify(s.action.kind)       # recomputed: a PlannedStep's own field is not trusted
        if s.action_class is not None and s.action_class > cls:
            cls = s.action_class            # a stronger class recorded on the step is kept, never a weaker one
        # a methodology dependency on an EARLIER crossing step orders the missions; a dependency on a step that
        # did not cross (recommended only) is the human's, and a back-edge from a broken cycle is dropped
        deps = tuple(sorted({first_index[t] for t in s.depends_on if t in first_index}))
        first_index.setdefault(s.action.target_condition, len(steps))
        steps.append(_step_dict(s.action.kind.value, s.action.target_condition, cls,
                                authority=s.action.authority().name, disposition_=s.disposition.value,
                                verify=s.action.verification_condition, depends_on=deps))
    classes = [parse_class(st["action_class"]) for st in steps]
    constraints = _constraints_for((), classes, floor=_autonomy_scope(plan.autonomy))
    goal = f"Advance deal {plan.deal_ref} ({plan.methodology}, stage {plan.derived_stage or 'unknown'})"
    budget = _check_budget(budget_usd)
    spec = ClosePlanMissionSpec(goal=goal, deal_ref=plan.deal_ref, constraints=constraints, steps=tuple(steps),
                                policy_refs=permissions_for(classes), grants=granted, budget_usd=budget,
                                autonomy=plan.autonomy.name,
                                root=_root_of(plan.deal_ref, steps))
    return validate_spec(spec)


def _child_grants(parent: ClosePlanMissionSpec, grants: Optional[Sequence[str]]) -> Tuple[str, ...]:
    if grants is None:
        return parent.grants
    child = validate_grants(grants)
    extra = [g for g in child if g not in parent.grants]
    if extra:
        raise AuthorityError(f"a derived spec cannot hold grants its parent does not: {extra}")
    return child


def _child_budget(parent: ClosePlanMissionSpec, budget_usd: Optional[float]) -> float:
    if budget_usd is None:
        return parent.budget_usd
    budget = _check_budget(budget_usd)
    if not budget <= parent.budget_usd:
        raise AuthorityError(f"a derived spec cannot have a larger budget ({budget_usd}) than its parent "
                             f"({parent.budget_usd})")
    return budget


def _derive(parent: ClosePlanMissionSpec, *, steps: Sequence[Mapping[str, Any]], grants: Optional[Sequence[str]],
            budget_usd: Optional[float], constraints: Sequence[str], lineage: str, **changes: Any
            ) -> ClosePlanMissionSpec:
    parent = validate_spec(parent)
    if isinstance(constraints, (str, bytes)):
        raise AuthorityError("constraints must be a list of approval tokens")
    extra = [c for c in constraints if not isinstance(c, str) or not c.startswith("approval:")]
    if extra:
        raise AuthorityError(f"a derived spec may only add approval constraints, not {extra}")
    classes = [parse_class(st.get("action_class")) for st in steps]
    child = replace(parent, steps=tuple(dict(st) for st in steps), grants=_child_grants(parent, grants),
                    policy_refs=permissions_for(classes), budget_usd=_child_budget(parent, budget_usd),
                    constraints=_constraints_for((*parent.constraints, *constraints), classes),
                    lineage=(*parent.lineage, lineage), origin=parent.origin or parent, **changes)
    return validate_spec(child)


def retry_spec(parent: ClosePlanMissionSpec, *, grants: Optional[Sequence[str]] = None,
               budget_usd: Optional[float] = None, constraints: Sequence[str] = ()) -> ClosePlanMissionSpec:
    """A retry of ``parent``: the same steps, at most the parent's grants and budget, at least its approval
    constraints. A retry that asks for more is refused."""
    return _derive(parent, steps=parent.steps, grants=grants, budget_usd=budget_usd, constraints=constraints,
                   lineage="retry", attempt=parent.attempt + 1)


def delegate_spec(parent: ClosePlanMissionSpec, *, to_agent: str, grants: Optional[Sequence[str]] = None,
                  budget_usd: Optional[float] = None, constraints: Sequence[str] = (),
                  runtime: Optional[MissionRuntimeLike] = None, principal: Any = None,
                  tenant: str = "") -> ClosePlanMissionSpec:
    """Hand ``parent`` to another agent with the same or narrower grants and budget and the same or stronger
    approval constraints. The delegate's own authority is not consulted: it receives only what the delegated spec
    carries. It cannot reach the parent's authority through another spec under the same root either: once the
    root's original is recorded under the owner's principal, a spec that is not delegated (the original, a retry
    of it or a decomposition) is accepted only from that principal (see :func:`submit_spec`). The agent name must
    be well formed and differ from the current delegate; it is the principal id the delegate will submit with (a
    delegated spec is accepted only from that principal). A principal id that contains ``:`` (``approver:t1``)
    is not a well-formed agent name, so such a principal cannot be a delegate.

    With ``runtime``, this is the owner's hand-off: the parent's original is registered under ``principal`` (the
    owner's verified principal, which must not be the delegate) before the delegated spec is returned
    (:func:`register_original`), so the delegate cannot register an original of its own making first. Without a
    runtime nothing is recorded, and the delegated spec is accepted only once the owner has registered or
    submitted the original."""
    agent = _check_agent(to_agent)
    if agent == parent.delegate:
        raise AuthorityError(f"{agent!r} already holds this spec")
    child = _derive(parent, steps=parent.steps, grants=grants, budget_usd=budget_usd, constraints=constraints,
                    lineage=f"delegate:{agent}", delegate=agent)
    if runtime is not None:
        if principal is None or getattr(principal, "id", None) in _delegates(child):
            raise AuthorityError("the hand-off registers the original under the owner's verified principal, which "
                                 "is not one of the delegates")
        register_original(child.origin, runtime, principal=principal, tenant=tenant)
    return child


def decompose_step(parent: ClosePlanMissionSpec, index: int, sub_steps: Sequence[Mapping[str, Any]], *,
                   grants: Optional[Sequence[str]] = None, budget_usd: Optional[float] = None,
                   constraints: Sequence[str] = ()) -> ClosePlanMissionSpec:
    """Replace ``parent.steps[index]`` with ``sub_steps`` (each a mapping with at least ``kind``); the other steps
    stay. Every sub-step works on the decomposed step's target. Each sub-step takes the stronger of its own kind's class and the parent step's class; a sub-step that
    declares a weaker ``action_class`` than the parent step is refused, as is an unknown kind. Ordering is kept:
    the first sub-step depends on what the decomposed step depended on, each later sub-step on the one before,
    and a step that depended on the decomposed step depends on the last sub-step. Grants, budget and approval
    constraints follow the same rules as :func:`retry_spec`; a sub-step that needs a class grant the parent
    does not hold is refused. The child shares the parent's root, so its missions draw on the same budget."""
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(parent.steps):
        raise AuthorityError(f"no step {index!r} to decompose")
    if not sub_steps:
        raise AuthorityError("a decomposition needs at least one sub-step")
    origin = parent.steps[index]
    parent_cls = parse_class(origin.get("action_class"))
    out = []
    for sub in sub_steps:
        if "target" in sub and str(sub["target"]) != str(origin.get("target", "")):
            raise AuthorityError(f"a sub-step works on the decomposed step's target {origin.get('target')!r}, "
                                 f"not {sub['target']!r}")
        own = classify(sub.get("kind"))
        if "action_class" in sub and parse_class(sub["action_class"]) < parent_cls:
            raise AuthorityError(f"sub-step {sub.get('kind')!r} cannot be reclassified below "
                                 f"{parent_cls.token}, the class of the step it decomposes")
        declared = parse_class(sub["action_class"]) if "action_class" in sub else parent_cls
        cls = max(own, parent_cls, declared)
        out.append(_step_dict(_kind_value(sub.get("kind")), str(origin.get("target", "")),
                              cls, authority=str(origin.get("authority", "")),
                              disposition_=str(origin.get("disposition", "")),
                              verify=str(sub.get("verify", origin.get("verify", ""))),
                              decomposed_from=index))
    n = len(out)

    def shift(d: int) -> int:                         # parent index -> child index
        return d if d < index else (index + n - 1 if d == index else d + n - 1)

    origin_deps = tuple(origin.get("depends_on", ()))
    for j, st in enumerate(out):
        st["depends_on"] = tuple(shift(d) for d in origin_deps) if j == 0 else (index + j - 1,)
    steps = ([{**dict(st), "depends_on": tuple(st.get("depends_on", ()))} for st in parent.steps[:index]] + out
             + [{**dict(st), "depends_on": tuple(sorted({shift(d) for d in st.get("depends_on", ())}))}
                for st in parent.steps[index + 1:]])
    return _derive(parent, steps=steps, grants=grants, budget_usd=budget_usd, constraints=constraints,
                   lineage=f"decompose:{index}")


def _kind_value(kind: Any) -> str:
    return kind.value if isinstance(kind, InterventionKind) else str(kind)


# ── submission: bound, restricted, ordered, budgeted ────────────────────────────────────────────────
_IN_FLIGHT = {"planning", "simulating", "running", "waiting_human", "waiting_reconciliation", "paused"}
_NOT_STARTED = {"planning", "simulating", "waiting_human", "paused"}
_TERMINAL = {"succeeded", "failed", "cancelled"}
_SUCCEEDED = "succeeded"
_NEEDS_HUMAN = {"compensation_failed"}      # the side effect may remain: a human resolves it, never a re-run
_HEX24 = "[0-9a-f]{24}"
_CAP = r"[0-9][0-9.e+-]{0,31}"
_RUN_TAG = re.compile(rf" \[deal-closing v=2 kid=([0-9a-f]{{8}}) root=(dcs_{_HEX24}) spec=({_HEX24}) step=({_HEX24}) "
                      rf"origin=({_HEX24}) cap=({_CAP}) mac=([0-9a-f]{{64}})\]\Z")
_ORIGINAL_TAG = re.compile(rf" \[deal-closing-original v=2 kid=([0-9a-f]{{8}}) root=(dcs_{_HEX24}) "
                           rf"origin=({_HEX24}) cap=({_CAP}) mac=([0-9a-f]{{64}})\]\Z")
_RECORD_DOMAIN = b"redevops/deal-closing-record/v2"
#: the approval secret in force before the last rotation, used only to verify the deal-closing record
PREVIOUS_SECRET_ENV = "AGENTIC_OS_DEAL_CLOSING_PREVIOUS_SECRET"
_RESOLVED_EVENT = "DealClosingRecordResolved"
_RESOLUTIONS = ("adopt", "disregard")
_DISPATCH_LOCK = threading.RLock()
_CREATED_CACHE: "weakref.WeakKeyDictionary[Any, Dict[str, Optional[dict]]]" = weakref.WeakKeyDictionary()
_PERMISSION_OF = {perm: cls for cls, perms in CLASS_PERMISSIONS.items() for perm in perms}


def _state(mission: Any) -> str:
    st = getattr(mission, "state", None)
    return str(getattr(st, "value", st) or "")


def _step_id(deal_ref: str, step: Mapping[str, Any]) -> str:
    """The identity of a step across every spec and root: its deal, kind and target."""
    return _digest(["step", deal_ref, *_key(step)])


def _spec_id(v: ClosePlanMissionSpec) -> str:
    return _digest({f: getattr(v, f) for f in ("goal", "deal_ref", "constraints", "policy_refs", "grants",
                                               "budget_usd", "autonomy", "delegate", "attempt", "lineage", "root")}
                   | {"steps": [dict(st) for st in v.steps]})


def _origin_digest(o: ClosePlanMissionSpec) -> str:
    """Everything an original spec decides: deal, steps, goal, autonomy, approval, budget and grants."""
    return _digest({"deal": o.deal_ref, "steps": [dict(st) for st in o.steps], "goal": o.goal,
                    "autonomy": o.autonomy, "constraints": list(o.constraints), "budget": o.budget_usd,
                    "grants": sorted(o.grants)})


# ── the signing keys ─────────────────────────────────────────────────────────────────────────────────
def _configured_secrets() -> Tuple[str, str]:
    """(current, previous): the deployment's approval secret (``AGENTIC_OS_APPROVAL_SECRET``) and, during a
    planned rotation, the one before it (:data:`PREVIOUS_SECRET_ENV`), both resolved by
    ``secrets.bootstrap.managed_secret`` (the stored value, else the environment). Never raises."""
    try:
        from ..mission.approval import ENV_SECRET  # noqa: PLC0415
        from ..secrets.bootstrap import managed_secret  # noqa: PLC0415
        return managed_secret(ENV_SECRET), managed_secret(PREVIOUS_SECRET_ENV)
    except Exception:  # noqa: BLE001 — no secret store: no keys, and nothing is submitted
        return "", ""


def _derive_key(secret: str) -> Tuple[str, bytes]:
    """(key id, key): a key derived from ``secret`` for this record only, and an id that names it without
    revealing it."""
    key = hmac.new(secret.encode(), _RECORD_DOMAIN, hashlib.sha256).digest()
    return hmac.new(key, b"key-id", hashlib.sha256).hexdigest()[:8], key


@dataclass(frozen=True)
class _Keys:
    kid: str                         # the key new records are signed with
    key: bytes
    accepted: Mapping[str, bytes]    # every key a record may verify with: the current one and the previous one


def _keys() -> _Keys:
    current, previous = _configured_secrets()
    if not current:
        raise AuthorityError("deal-closing submission signs its record with the deployment's approval secret "
                             "(AGENTIC_OS_APPROVAL_SECRET), and none is configured; refusing to submit")
    kid, key = _derive_key(current)
    accepted = {kid: key}
    if previous and previous != current:
        pkid, pkey = _derive_key(previous)
        accepted.setdefault(pkid, pkey)
    return _Keys(kid, key, accepted)


def _mac(key: bytes, **fields: Any) -> str:
    return hmac.new(key, json.dumps(fields, sort_keys=True, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()


def _signed_fields(*, root: str, spec: str, step: str, origin: str, cap: str, tenant: str, selected: str,
                   allowed: Sequence[str], policy_refs: Sequence[str], constraints: Sequence[str], usd: float,
                   principal: Optional[str] = None) -> dict:
    return {"v": 2, "kind": "run", "root": root, "spec": spec, "step": step, "origin": origin, "cap": cap,
            "tenant": tenant or None, "template": MISSION_TEMPLATE, "selected": selected, "allowed": sorted(allowed),
            "policy_refs": list(policy_refs), "constraints": list(constraints), "usd": repr(float(usd)),
            "principal": principal or None}


def _original_fields(*, root: str, origin: str, cap: str, tenant: str, principal: Optional[str] = None) -> dict:
    return {"v": 2, "kind": "original", "root": root, "origin": origin, "cap": cap, "tenant": tenant or None,
            "template": MISSION_TEMPLATE, "principal": principal or None}


def _resolution_fields(*, mission_id: str, goal: str, tenant: str, resolution: str, operator: str,
                       reason: str) -> dict:
    return {"v": 2, "kind": "resolution", "mission": mission_id, "goal": _digest(goal), "tenant": tenant or None,
            "resolution": resolution, "operator": operator, "reason": reason}


def _recorded_principal(created: Mapping[str, Any]) -> Optional[str]:
    """The principal id the runtime recorded on ``MissionCreated`` (who created the mission), if any."""
    p = created.get("principal")
    return p if isinstance(p, str) and p else None


def _verify(keys: _Keys, kid: str, mac: str, fields: dict) -> bool:
    key = keys.accepted.get(kid)
    return key is not None and hmac.compare_digest(_mac(key, **fields), mac)


def _finite_cap(cap_s: str) -> Optional[float]:
    try:
        cap = float(cap_s)
    except ValueError:
        return None
    return cap if math.isfinite(cap) and cap > 0 else None


def _shape(created: Mapping[str, Any]) -> Optional[dict]:
    """The facts a run's MAC covers, if ``created`` has the shape of a run this plane makes: bound to a
    capability listed in its ``allowed_capabilities``, ``policy_refs`` exactly one class permission, constraints
    at least that class's floor, and a finite budget above zero."""
    selected, allowed = created.get("selected_capability"), created.get("allowed_capabilities")
    refs, constraints = created.get("policy_refs"), created.get("constraints")
    usd = (created.get("budget") or {}).get("usd")
    if not (created.get("bind_selected") is True and isinstance(selected, str) and selected
            and isinstance(allowed, list) and selected in allowed and all(isinstance(x, str) for x in allowed)
            and isinstance(refs, list) and len(refs) == 1 and refs[0] in _PERMISSION_OF
            and isinstance(constraints, list) and all(isinstance(c, str) for c in constraints)
            and isinstance(usd, (int, float)) and not isinstance(usd, bool) and math.isfinite(usd) and usd > 0):
        return None
    if approval_scope_of(constraints) < policy_for(_PERMISSION_OF[refs[0]]).approval:
        return None
    return {"selected": selected, "allowed": allowed, "policy_refs": refs, "constraints": constraints,
            "usd": float(usd)}


def _validated(created: Mapping[str, Any], keys: _Keys, tenant: str) -> Optional[dict]:
    """The run record of one ``MissionCreated`` payload, or None if it is not a run this plane signed for
    ``tenant``. Two independent checks bind the tenant: the payload's recorded tenant must be ``tenant``, and the
    MAC covers ``tenant``."""
    if created.get("template") != MISSION_TEMPLATE or (created.get("tenant") or None) != (tenant or None):
        return None
    tag = _RUN_TAG.search(str(created.get("goal") or ""))
    shape = _shape(created)
    if tag is None or shape is None:
        return None
    kid, root, spec, step, origin, cap_s, mac = tag.groups()
    cap = _finite_cap(cap_s)
    if cap is None:
        return None
    fields = _signed_fields(root=root, spec=spec, step=step, origin=origin, cap=cap_s, tenant=tenant,
                            selected=shape["selected"], allowed=shape["allowed"], policy_refs=shape["policy_refs"],
                            constraints=shape["constraints"], usd=shape["usd"], principal=_recorded_principal(created))
    if not _verify(keys, kid, mac, fields):
        return None
    return {"root": root, "spec": spec, "step": step, "origin": origin, "cap": cap, "usd": shape["usd"],
            "principal": _recorded_principal(created)}


def _validated_original(created: Mapping[str, Any], keys: _Keys, tenant: str) -> Optional[dict]:
    if created.get("template") != MISSION_TEMPLATE or (created.get("tenant") or None) != (tenant or None):
        return None
    tag = _ORIGINAL_TAG.search(str(created.get("goal") or ""))
    if tag is None:
        return None
    kid, root, origin, cap_s, mac = tag.groups()
    cap, registrant = _finite_cap(cap_s), _recorded_principal(created)
    if registrant is None or cap is None or not _verify(
            keys, kid, mac, _original_fields(root=root, origin=origin, cap=cap_s, tenant=tenant, principal=registrant)):
        return None
    return {"root": root, "origin": origin, "cap": cap, "principal": registrant}


@dataclass(frozen=True)
class _Run:
    mission_id: str
    root: str
    spec: str
    step: str
    origin: str
    cap: float
    usd: float
    state: str
    principal: Optional[str] = None      # who created it (the registrant, when it is the first record of its root)
    adopted: bool = False


@dataclass(frozen=True)
class _Original:
    mission_id: str
    root: str
    origin: str
    cap: float
    principal: Optional[str] = None      # the verified principal that registered it


@dataclass(frozen=True)
class _Unknown:
    mission_id: str
    root: str
    step: str
    state: str
    origin: str = ""
    cap: str = ""


@dataclass(frozen=True)
class _Record:
    entries: Tuple[Any, ...]            # _Run and _Original, oldest first
    unknown: Tuple[_Unknown, ...]

    @property
    def runs(self) -> Tuple[_Run, ...]:
        return tuple(e for e in self.entries if isinstance(e, _Run))


def _created_payloads(runtime: Any) -> List[Tuple[str, dict]]:
    """(mission id, MissionCreated payload) of every deal-closing mission in the runtime's log, oldest first.
    The payloads never change, so they are cached per store; each call still lists the store's mission ids."""
    store, repo = getattr(runtime, "store", None), getattr(runtime, "repo", None)
    if not (callable(getattr(store, "mission_ids", None)) and callable(getattr(store, "for_mission", None))
            and callable(getattr(repo, "created", None)) and callable(getattr(repo, "state", None))):
        raise AuthorityError("the runtime's mission log cannot be read, so earlier submissions cannot be checked; "
                             "refusing to submit")
    refresh = getattr(store, "refresh", None)
    if callable(refresh):
        refresh()
    try:
        cache = _CREATED_CACHE.setdefault(store, {})
    except TypeError:
        cache = {}
    out = []
    for mid in store.mission_ids():
        if mid not in cache:
            created = repo.created(mid) or {}
            cache[mid] = dict(created) if created.get("template") == MISSION_TEMPLATE else None
        if cache[mid] is not None:
            out.append((mid, cache[mid]))
    return out


def _resolution(runtime: Any, mission_id: str, created: Mapping[str, Any], keys: _Keys, tenant: str
                ) -> Optional[str]:
    """The operator's verified resolution of an unknown mission ("adopt" or "disregard"), the latest one."""
    found = None
    for ev in runtime.store.for_mission(mission_id):
        if getattr(ev, "type", None) != _RESOLVED_EVENT:
            continue
        p = getattr(ev, "payload", None) or {}
        try:
            fields = _resolution_fields(mission_id=mission_id, goal=str(created.get("goal") or ""), tenant=tenant,
                                        resolution=p["resolution"], operator=p["operator"], reason=p["reason"])
        except (KeyError, TypeError):
            continue
        if p.get("resolution") in _RESOLUTIONS and _verify(keys, str(p.get("kid")), str(p.get("mac")), fields):
            found = p["resolution"]
    return found


def _read_record(runtime: Any, keys: _Keys, tenant: str) -> _Record:
    """The tenant's record in the runtime's log, oldest first, with each run's current state.

    A mission of the tenant with the deal-closing template, bound (``bind_selected``) and carrying a run tag that
    does not verify as a run is UNKNOWN: a run signed with a key this process does not have (a rotation, or two
    processes with different secrets) or a forgery. An unknown mission is not a run, but it blocks its step and
    its root until an operator resolves it (:func:`resolve_unknown_mission`). An adopted mission counts as a run
    of its step, but takes the original, the cap and the registrant of its root's first verified record, never
    its own tag's; without such a record it stays unknown. Every other mission without a valid record is
    ignored: it is not a run, blocks nothing and spends no budget. A spec makes at most one mission per step, so
    a second mission with the same (spec, step) is a copy and is ignored."""
    live = getattr(runtime, "_missions", None) or {}

    def state_of(mid: str) -> str:
        m = live.get(mid)
        return _state(m) if m is not None else _state(SimpleNamespace(state=runtime.repo.state(mid)))

    rows: List[Tuple[str, str, Any]] = []        # (kind, mission id, data), in log order
    anchor: Dict[str, Any] = {}                  # root -> its first verified record (a run or a registration)
    for mid, created in _created_payloads(runtime):
        rec = _validated(created, keys, tenant)
        if rec is not None:
            rows.append(("run", mid, rec))
            anchor.setdefault(rec["root"], rec)
            continue
        orig = _validated_original(created, keys, tenant)
        if orig is not None:
            rows.append(("original", mid, orig))
            anchor.setdefault(orig["root"], orig)
            continue
        tag = _RUN_TAG.search(str(created.get("goal") or ""))
        if (tag is None or created.get("bind_selected") is not True
                or (created.get("tenant") or None) != (tenant or None)):
            continue
        resolution = _resolution(runtime, mid, created, keys, tenant)
        if resolution == "disregard":
            continue
        rows.append(("adopt" if resolution == "adopt" else "unknown", mid, (created, tag.groups())))

    entries: List[Any] = []
    unknown: List[_Unknown] = []
    seen = set()
    for kind, mid, data in rows:
        if kind == "original":
            entries.append(_Original(mid, data["root"], data["origin"], data["cap"], data["principal"]))
            continue
        if kind in ("adopt", "unknown"):
            created, (_kid, root, spec, step, origin, cap_s, _mac_s) = data
            shape, first = _shape(created), anchor.get(root)
            if kind == "unknown" or shape is None or _finite_cap(cap_s) is None or first is None:
                unknown.append(_Unknown(mid, root, step, state_of(mid), origin, cap_s))
                continue
            data = {"root": root, "spec": spec, "step": step, "origin": first["origin"], "cap": first["cap"],
                    "usd": shape["usd"], "principal": first["principal"]}
        if (data["spec"], data["step"]) in seen:
            continue
        seen.add((data["spec"], data["step"]))
        entries.append(_Run(mid, data["root"], data["spec"], data["step"], data["origin"], data["cap"], data["usd"],
                            state_of(mid), data["principal"], kind == "adopt"))
    return _Record(tuple(entries), tuple(unknown))


def _verified(runtime: Any, principal: Any) -> Any:
    """``principal`` if it is an ``AuthenticatedPrincipal`` whose proof the runtime's principal verifier accepts;
    otherwise the call is refused. A hand-built ``Principal`` is not an identity."""
    from ..mission.principal import AuthenticatedPrincipal  # noqa: PLC0415
    verifier = getattr(runtime, "principal_verifier", None)
    if not callable(verifier):
        raise AuthorityError("the runtime cannot verify a principal; refusing")
    if not isinstance(principal, AuthenticatedPrincipal) or not verifier().verify(principal):
        raise AuthorityError("the principal is not authenticated (an AuthenticatedPrincipal the runtime's verifier "
                             "accepts is required)")
    return principal


def _tenant_for(tenant: Any, principal: Any, runtime: Any) -> str:
    """The tenant a call is for. With a principal: it must be verified by the runtime, and the tenant is its own (an
    explicit ``tenant`` must agree), except that a verified principal for every tenant (``*``) acts for the
    ``tenant`` it names. Without a principal only the single tenant ``""`` is accepted."""
    if not isinstance(tenant, str):
        raise AuthorityError("tenant must be a string")
    if principal is None:
        if tenant:
            raise AuthorityError(f"tenant {tenant!r} needs a verified principal; without one only the single "
                                 "tenant '' is accepted")
        return ""
    from ..mission.principal import ALL_TENANTS  # noqa: PLC0415
    ptenant = _verified(runtime, principal).tenant
    if ptenant == ALL_TENANTS:                     # a verified principal for every tenant acts for the one it names
        return tenant
    if not isinstance(ptenant, str):
        raise AuthorityError("the principal has no tenant")
    if tenant and tenant != ptenant:
        raise AuthorityError(f"tenant {tenant!r} is not the principal's tenant")
    return ptenant


_OPERATOR_ROLES = ("admin", "approver")


def _check_operator(runtime: Any, operator: Any) -> Any:
    """A verified principal that may resolve the record: an ``admin`` or ``approver`` role, never a requester."""
    p = _verified(runtime, operator)
    roles = tuple(getattr(p, "roles", ()) or ())
    if "requester" in roles or not any(r in _OPERATOR_ROLES for r in roles):
        raise AuthorityError(f"principal {p.id!r} may not resolve the deal-closing record (needs the admin or "
                             "approver role)")
    return p


class SubmissionLedger:
    """A read-only view of what has been submitted to a runtime for one tenant: the verified runs in the
    runtime's mission log, and the unknown missions (see :func:`ledger_for`). Nothing is kept in memory between
    calls, so every runtime object over the same store, and a runtime after a restart, sees the same record."""

    def __init__(self, record: _Record) -> None:
        self._runs = record.runs
        self.unknown: Tuple[str, ...] = tuple(u.mission_id for u in record.unknown)

    def spent(self, root: str) -> float:
        """Budget given to the runs of a root so far (a failed run's share counts)."""
        return sum(r.usd for r in self._runs if r.root == root)

    def submitted(self, spec: ClosePlanMissionSpec) -> bool:
        sid = _spec_id(validate_spec(spec))
        return any(r.spec == sid for r in self._runs)

    def missions(self, spec: ClosePlanMissionSpec) -> Tuple[Tuple[str, ...], ...]:
        """For each step of ``spec``: the ids of every verified run of that step (any spec, any root)."""
        v = validate_spec(spec)
        return tuple(tuple(r.mission_id for r in self._runs if r.step == _step_id(v.deal_ref, st))
                     for st in v.steps)


def ledger_for(runtime: Any, *, tenant: str = "", principal: Any = None) -> SubmissionLedger:
    """The submission record of ``runtime`` for the tenant (see :func:`submit_spec`), read from its log now."""
    return SubmissionLedger(_read_record(runtime, _keys(), _tenant_for(tenant, principal, runtime)))


def resolve_unknown_mission(runtime: Any, mission_id: str, *, operator: Any, reason: str, resolution: str,
                            tenant: str = "") -> None:
    """An operator's decision about an UNKNOWN mission (a deal-closing run no configured key verifies), recorded
    in the runtime's log with the operator's principal id and the reason, and signed with the current key over
    the mission id, its goal, the tenant, the operator and the reason:

    - ``"adopt"``: the operator confirms this plane made it; it counts as a run of the step its tag names (its
      state, its share of the budget). It never sets or raises its root's original or cap: it takes those of the
      root's first verified record (a registration or a verified run), and it is refused when the root has none
      (register the original again first, :func:`register_original`). Only a mission with the shape of a run and
      a finite cap can be adopted;
    - ``"disregard"``: the operator confirms it is not a run; it is ignored. Only for a mission that has ended
      (succeeded, failed or cancelled): cancel one in flight first.

    ``operator`` is a verified principal (the runtime's principal verifier) with the ``admin`` or ``approver``
    role; its tenant sets the tenant (an all-tenant admin names it with ``tenant``). This is the only way to
    release an unknown mission; submission and advance never do it."""
    keys = _keys()
    op = _check_operator(runtime, operator)
    tenant = _tenant_for(tenant, op, runtime)
    if resolution not in _RESOLUTIONS:
        raise AuthorityError(f"resolution must be one of {_RESOLUTIONS}")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise AuthorityError("a resolution needs a reason (at most 1000 characters)")
    with _DISPATCH_LOCK:
        record = _read_record(runtime, keys, tenant)
        target = next((u for u in record.unknown if u.mission_id == mission_id), None)
        if target is None:
            raise AuthorityError(f"mission {mission_id!r} is not an unknown deal-closing mission of this tenant")
        created = runtime.repo.created(mission_id) or {}
        if resolution == "adopt":
            if _shape(created) is None or _finite_cap(target.cap) is None:
                raise AuthorityError(f"mission {mission_id!r} does not have the shape of a deal-closing run; it "
                                     "cannot be adopted")
            if not any(isinstance(e, _Original) or (isinstance(e, _Run) and not e.adopted)
                       for e in record.entries if e.root == target.root):
                raise AuthorityError(f"root {target.root} has no registered original; an adopted mission takes "
                                     "its root's original and cap, so register the original first")
        if resolution == "disregard" and target.state not in _TERMINAL:
            raise AuthorityError(f"mission {mission_id!r} is {target.state or 'unknown'}; cancel it before "
                                 "disregarding it")
        fields = _resolution_fields(mission_id=mission_id, goal=str(created.get("goal") or ""), tenant=tenant,
                                    resolution=resolution, operator=op.id, reason=reason)
        runtime.store.append(_RESOLVED_EVENT, mission_id, {"resolution": resolution, "operator": op.id,
                                                          "operator_principal": op.record(), "reason": reason,
                                                          "kid": keys.kid, "mac": _mac(keys.key, **fields)})


def _supports_allowed_capabilities(runtime: Any) -> bool:
    """Feature-detect the runtime's ``allowed_capabilities`` (an explicit parameter of ``create_mission``, not a
    ``**kwargs`` catch-all), which restricts every dispatch of the mission, forks included, to the listed names.
    A signature can lie (a wrapper); what the runtime recorded on the mission is checked after creation too."""
    try:
        param = inspect.signature(runtime.create_mission).parameters.get("allowed_capabilities")
    except (AttributeError, TypeError, ValueError):
        return False
    return param is not None and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                                inspect.Parameter.KEYWORD_ONLY)


def _checked_binding(v: ClosePlanMissionSpec, registry: Any, bind: Mapping[str, str]) -> List[Tuple[str, List[str], Tuple[str, ...]]]:
    """For each step: (capability, allowed capabilities, policy_refs). Refuses a binding that does not declare
    exactly the step's class permission, a compensating capability that does not, and declarations that do not
    bound the mission. These are defence in depth: the runtime's ``allowed_capabilities`` is what restricts
    execution."""
    from ..mission.compensation import declared_undo  # noqa: PLC0415 — the kernel's own reading of a declaration
    caps = list(registry.all())
    out = []
    for step in v.steps:
        cls = parse_class(step["action_class"])
        name = bind.get(step["kind"])
        if not isinstance(name, str) or not name:
            raise AuthorityError(f"step {step['kind']!r} is not bound to a capability")
        cap = registry.get(name)
        if cap is None:
            raise AuthorityError(f"capability {name!r} is not registered")
        refs = permissions_for([cls])
        if capability_class(cap) is not cls or not all(p in refs for p in (cap.permissions or ())):
            raise AuthorityError(f"capability {name!r} declares {list(cap.permissions or ())}; step "
                                 f"{step['kind']!r} ({cls.token}) needs exactly {list(refs)}")
        allowed = [name]
        try:
            undo = declared_undo(cap)
        except (TypeError, ValueError) as exc:
            raise AuthorityError(f"capability {name!r} declares an invalid compensation: {exc}") from None
        if undo:    # the runtime resolves a compensating capability outside the mission's scoping: check it here
            ucap = registry.get(undo)
            if ucap is None or capability_class(ucap) is None or capability_class(ucap) > cls \
                    or not all(p in refs for p in (ucap.permissions or ())):
                raise AuthorityError(f"capability {name!r} compensates with {undo!r}, which does not declare "
                                     f"{list(refs)}")
            allowed.append(undo)
        allowed += [p for p in _read_backs(cap) if p not in allowed and _read_back_runs(registry.get(p), refs)]
        problems = capability_problems(caps, refs, bound=(name,))
        if problems:
            raise AuthorityError("capability declarations do not bound this mission: " + "; ".join(problems))
        out.append((name, allowed, refs))
    return out


def _read_backs(cap: Any) -> List[str]:
    """The read-backs a capability's compensation declares (``verify``, ``preconditions``), in that order."""
    from ..mission.compensation import coerce  # noqa: PLC0415 — the kernel's own reading of a declaration
    cs = coerce(getattr(cap, "compensation", None))     # an invalid declaration was refused by declared_undo already
    return [p for p in (cs.verify, cs.preconditions) if isinstance(p, str) and p] if cs is not None else []


def _read_back_runs(probe: Any, refs: Sequence[str]) -> bool:
    """Whether this read-back is added to the mission's ``allowed_capabilities`` for a step granted ``refs``: it is
    registered, declares no effect, and the step's grants cover every permission it requires (for a read-back of
    an external-communication, negotiation or binding step, that is the step's class permission; see
    ``capability_problems``). Being allowed is necessary, not sufficient: at compensation the runtime still applies
    its read-back gate, so under ``approval:all`` (a binding commitment, or an autonomy level below
    APPROVAL_GATED), ``approval:cap:<read-back>`` or a registered ``approval_required`` it refuses the read-back
    (``probe_requires_approval``) rather than run it without a person. A read-back that is left out, or refused,
    is recorded and the undo surfaced for a person (a ``verify`` never reads as verified, a failed
    ``preconditions`` check leaves the effect in place)."""
    from ..mission.grants import required_permissions  # noqa: PLC0415
    from ..mission.runtime import _declares_effect  # noqa: PLC0415 — the kernel's own "registry-declared read-only"
    return probe is not None and not _declares_effect(probe) and all(p in refs for p in required_permissions(probe))


def _common_checks(runtime: Any) -> Any:
    """The runtime facilities every submission needs; returns its ``cancel_mission``."""
    if not _supports_allowed_capabilities(runtime):
        raise AuthorityError("the runtime cannot restrict a mission to its bound capability "
                             "(create_mission has no allowed_capabilities); refusing to submit")
    registry = getattr(runtime, "registry", None)
    if registry is None or not callable(getattr(registry, "all", None)) or not callable(getattr(registry, "get", None)):
        raise AuthorityError("the runtime's capability registry cannot be inspected; refusing to submit")
    cancel = getattr(runtime, "cancel_mission", None)
    if not callable(cancel):
        raise AuthorityError("the runtime cannot cancel a mission; refusing to submit")
    return cancel


def _refuse_unknown(record: _Record, root: str, steps: Iterable[str]) -> None:
    steps = set(steps)
    blocking = [u for u in record.unknown if u.root == root or u.step in steps]
    if blocking:
        what = "; ".join(f"{u.mission_id} (root={u.root} step={u.step} origin={u.origin} cap={u.cap} "
                         f"state={u.state or 'unknown'})" for u in blocking)
        raise AuthorityError(
            f"deal-closing missions {[u.mission_id for u in blocking]} carry a submission record that no configured "
            "key verifies (the approval secret was rotated without AGENTIC_OS_DEAL_CLOSING_PREVIOUS_SECRET, two "
            "processes use different secrets, or the record was forged). Until an operator resolves each with "
            "resolve_unknown_mission, nothing is submitted or advanced for these steps or this spec's budget. "
            f"What their tags claim: {what}")


def _register(v: ClosePlanMissionSpec, runtime: Any, keys: _Keys, tenant: str, principal: Any, cancel: Any) -> Any:
    """Record ``v`` as the original of its root without any work: a mission that only carries the signed record
    (no capability, no permission, ``approval:all``) and the verified principal that registered it, cancelled as
    soon as it is created."""
    from ..mission.types import Budget  # noqa: PLC0415
    origin, cap_s = _origin_digest(v), repr(float(v.budget_usd))
    mac = _mac(keys.key, **_original_fields(root=v.root, origin=origin, cap=cap_s, tenant=tenant,
                                            principal=principal.id))
    tag = f" [deal-closing-original v=2 kid={keys.kid} root={v.root} origin={origin} cap={cap_s} mac={mac}]"
    mission = runtime.create_mission(f"{v.goal}: original registered (no work){tag}", constraints=["approval:all"],
                                     policy_refs=[], budget=Budget(usd=v.budget_usd), template=MISSION_TEMPLATE,
                                     tenant=tenant, principal=principal, inputs={"deal_ref": v.deal_ref,
                                                                                 "spec_root": v.root})
    mid = getattr(mission, "id", None)
    if mid:
        cancel(mid, reason="deal closing: a registration record only; it does no work")
    logged = _validated_original(runtime.repo.created(mid) or {}, keys, tenant) if mid else None
    if logged is None or (logged["root"], logged["origin"], logged["principal"]) != (v.root, origin, principal.id):
        raise AuthorityError("the runtime's log does not hold the signed registration")
    return mission


def register_original(spec: ClosePlanMissionSpec, runtime: MissionRuntimeLike, *, principal: Any,
                      tenant: str = "") -> None:
    """Record ``spec`` (an original, not a derived spec) as the original of its root, without creating any work,
    under ``principal``: a verified principal (the runtime's principal verifier), whose id the record keeps. A
    spec derived from it is accepted only from a principal other than the one that registered it (see
    :func:`submit_spec`). :func:`delegate_spec` with a runtime calls this for the owner; submitting the original
    with a principal records it too. Refused when another original is already recorded for the same steps;
    registering the same original again does nothing. A root whose only records no key verifies (after a
    rotation) can be registered again, so that an operator can adopt its runs."""
    v = validate_spec(spec)
    if v.origin is not None:
        raise AuthorityError("only an original spec can be registered")
    if principal is None:
        raise AuthorityError("registering an original needs a verified principal")
    cancel = _common_checks(runtime)
    keys = _keys()
    tenant = _tenant_for(tenant, principal, runtime)
    with _DISPATCH_LOCK:
        record = _read_record(runtime, keys, tenant)
        under_root = [e for e in record.entries if e.root == v.root]
        if under_root:
            if under_root[0].origin != _origin_digest(v):
                raise AuthorityError("these steps were first submitted from a different original spec (recorded by "
                                     f"{under_root[0].principal or 'no principal'})")
            return
        _register(v, runtime, keys, tenant, principal, cancel)


def _delegates(v: ClosePlanMissionSpec) -> set:
    """Every agent a spec was delegated to along its lineage."""
    names = {x.partition(":")[2] for x in v.lineage if isinstance(x, str) and x.startswith("delegate:")}
    return names | ({v.delegate} if v.delegate else set())


def _dispatch(spec: ClosePlanMissionSpec, runtime: Any, bind: Optional[Mapping[str, str]], *, first: bool,
              allot_usd: Optional[float] = None, tenant: str = "", principal: Any = None) -> Tuple[Any, ...]:
    v = validate_spec(spec)
    cap_allot = math.inf if allot_usd is None else _check_budget(allot_usd)
    if not v.steps:
        raise AuthorityError("a spec with no steps creates no mission")
    if bind is None or not isinstance(bind, Mapping):
        raise AuthorityError("bind must map each step kind to the capability that performs it")
    cancel = _common_checks(runtime)
    keys = _keys()
    tenant = _tenant_for(tenant, principal, runtime)
    delegates = _delegates(v)
    if v.delegate and getattr(principal, "id", None) != v.delegate:
        raise AuthorityError(f"a spec delegated to {v.delegate!r} is submitted by that delegate's verified "
                             "principal only")
    bound = _checked_binding(v, runtime.registry, bind)
    sid = _spec_id(v)
    origin = _origin_digest(v.origin or v)
    ids = [_step_id(v.deal_ref, st) for st in v.steps]
    from ..mission.types import Budget  # noqa: PLC0415 — keep the import of the kernel at the boundary

    with _DISPATCH_LOCK:
        record = _read_record(runtime, keys, tenant)
        _refuse_unknown(record, v.root, ids)
        runs = record.runs
        under_root = [e for e in record.entries if e.root == v.root]      # runs and registrations, oldest first
        root_runs = [r for r in runs if r.root == v.root]
        mine = [r for r in root_runs if r.spec == sid]
        if first:
            if mine:
                raise AuthorityError("this spec was already submitted; use advance_spec, or retry_spec after a "
                                     "failure")
            if v.origin is None and root_runs:
                raise AuthorityError("a spec with these steps for this deal was already submitted; use retry_spec")
            if v.origin is not None and not under_root:
                raise AuthorityError("a derived spec can be submitted only after its owner submitted or registered "
                                     "the original (register_original)")
        elif not mine:
            raise AuthorityError("advance_spec needs the spec exactly as it was submitted with submit_spec")
        if delegates and under_root and (under_root[0].principal is None or under_root[0].principal in delegates):
            raise AuthorityError("a delegated spec is accepted only when its original was registered (or submitted) "
                                 "by a verified principal other than the delegates it names; the owner hands it off "
                                 "with delegate_spec(..., runtime=, principal=)")
        registrant = under_root[0].principal if under_root else None
        if not delegates and registrant is not None and getattr(principal, "id", None) != registrant:
            raise AuthorityError(f"the original of these steps was recorded by {registrant!r}; a spec under it that is "
                                 "not delegated (the original, a retry or a decomposition) is accepted only from that "
                                 "principal, and a delegate submits only the spec delegated to it")
        if under_root and under_root[0].origin != origin:
            raise AuthorityError("these steps were first submitted from a different original spec (recorded by "
                                 f"{under_root[0].principal or 'no principal'}); derive from that spec (retry_spec) "
                                 "instead")
        cap = under_root[0].cap if under_root else v.budget_usd      # the first record under the root sets it
        spent = sum(r.usd for r in root_runs)
        by_step: Dict[str, List[_Run]] = {}
        for r in runs:                       # every root: a step is the same step whichever spec carries it
            by_step.setdefault(r.step, []).append(r)

        def done(i: int) -> bool:
            return any(r.state == _SUCCEEDED for r in by_step.get(ids[i], ()))

        def status(i: int) -> str:
            rs = by_step.get(ids[i], ())
            return _SUCCEEDED if done(i) else (rs[-1].state if rs else "not created")

        def needs_mission(i: int) -> bool:
            rs = by_step.get(ids[i], ())
            if any(r.state == _SUCCEEDED or r.state in _IN_FLIGHT or r.state in _NEEDS_HUMAN for r in rs):
                return False
            return not any(r.spec == sid for r in rs)   # failed or cancelled: re-run by another spec (a retry)

        # a dependency that no longer holds (cancelled or compensated after its dependant was created) stops the
        # dependant of this root before it starts
        for i, step in enumerate(v.steps):
            if all(done(d) for d in step.get("depends_on", ())):
                continue
            for r in by_step.get(ids[i], ()):
                if r.root == v.root and r.state in _NOT_STARTED:
                    cancel(r.mission_id, reason=f"deal closing: a step that {step['kind']} depends on no longer "
                                                "succeeded")
                    by_step[ids[i]] = [replace(x, state="cancelled") if x is r else x for x in by_step[ids[i]]]

        pending = [i for i in range(len(v.steps)) if needs_mission(i)]
        if mine:
            share = mine[0].usd
        else:
            allot = min(v.budget_usd, cap - spent, cap_allot)
            share = math.floor(allot / max(len(pending), 1) * 1e6) / 1e6 if pending else 0.0
            if pending and share <= 0:
                raise AuthorityError(f"the spec's budget is spent ({spent} of {cap})")
        cap_s = repr(float(cap))

        created = []
        for i in pending:
            step = v.steps[i]
            if not all(done(d) for d in step.get("depends_on", ())):
                continue                                         # created by advance_spec once its deps succeed
            if spent + share > cap + 1e-9:
                raise AuthorityError(f"creating step {i} would exceed the spec's budget ({cap})")
            name, allowed, refs = bound[i]
            deps = [{"step": d, "kind": v.steps[d]["kind"], "target": v.steps[d].get("target", ""),
                     "status": status(d)} for d in step.get("depends_on", ())]
            after = "; ".join(f"step {x['step']} {x['kind']} {x['status']}" for x in deps) or "nothing"
            mac = _mac(keys.key, **_signed_fields(root=v.root, spec=sid, step=ids[i], origin=origin, cap=cap_s,
                                                  tenant=tenant, selected=name, allowed=allowed, policy_refs=refs,
                                                  constraints=v.constraints, usd=share,
                                                  principal=getattr(principal, "id", None)))
            tag = (f" [deal-closing v=2 kid={keys.kid} root={v.root} spec={sid} step={ids[i]} origin={origin} "
                   f"cap={cap_s} mac={mac}]")
            goal = f"{v.goal}: step {i} {step['kind']} ({step['action_class']}) — depends on {after}{tag}"
            mission = runtime.create_mission(
                goal, constraints=list(v.constraints), policy_refs=list(refs), budget=Budget(usd=share),
                template=MISSION_TEMPLATE, selected_capability=name, bind_selected=True,
                allowed_capabilities=list(allowed), tenant=tenant, principal=principal,
                inputs={"deal_ref": v.deal_ref, "target": str(step.get("target", "")),
                        "verify": str(step.get("verify", "")), "action_class": step["action_class"],
                        "spec_root": v.root, "step": i, "depends_on": deps})
            recorded = getattr(mission, "allowed_capabilities", None)
            mid = getattr(mission, "id", None)
            logged = _validated(runtime.repo.created(mid) or {}, keys, tenant) if mid else None
            problem = None
            if recorded is None or sorted(recorded) != sorted(allowed):
                problem = f"the runtime recorded allowed_capabilities {recorded!r}, not {allowed!r}"
            elif logged is None or (logged["root"], logged["spec"], logged["step"]) != (v.root, sid, ids[i]):
                problem = "the runtime's log does not hold the mission's signed submission record"
            if problem:
                if mid:
                    cancel(mid, reason=f"deal closing: {problem}")
                raise AuthorityError(problem)
            spent += share
            by_step.setdefault(ids[i], []).append(_Run(mid, v.root, sid, ids[i], origin, cap, share,
                                                       _state(mission)))
            created.append(mission)
        if first and v.origin is None and not under_root and not created and principal is not None:
            _register(v, runtime, keys, tenant, principal, cancel)   # nothing ran, but the original is recorded
        return tuple(created)


def submit_spec(spec: ClosePlanMissionSpec, runtime: MissionRuntimeLike, *,
                bind: Optional[Mapping[str, str]], allot_usd: Optional[float] = None, tenant: str = "",
                principal: Any = None) -> Tuple[Any, ...]:
    """Submit a spec (or a retry, delegation or decomposition of one) and create the missions of the steps that
    are ready now; :func:`advance_spec` creates the rest as the steps they depend on succeed.

    ``bind`` maps each step's kind (``"send_contract"``) to the capability that performs it; every step must be
    bound. Refused before anything is created:

    - anything :func:`validate_spec` refuses (the canonical copy it returns is what is used);
    - a runtime whose ``create_mission`` has no ``allowed_capabilities`` parameter, or whose capability registry
      cannot be inspected;
    - a bound capability that does not declare exactly its step's class permission, or whose ``undo`` does not,
      and capability declarations that do not bound the mission (``capability_problems``). These registry checks
      are defence in depth: what restricts execution is the runtime's ``allowed_capabilities``;
    - a runtime whose mission log cannot be read or that cannot cancel a mission, and no signing secret
      (``AGENTIC_OS_APPROVAL_SECRET``);
    - a ``principal`` that is not an ``AuthenticatedPrincipal`` the runtime's principal verifier accepts; a
      ``tenant`` that disagrees with the principal's (only a verified all-tenant principal names one); and, with
      no principal, any ``tenant`` other than ``""``;
    - a spec already submitted; an original whose steps were already submitted for the deal (use
      :func:`retry_spec`); a spec whose original differs from the one first submitted or registered under its
      root; a derived spec submitted first under its root (the owner submits the original, registers it with
      :func:`register_original`, or hands it off with ``delegate_spec(..., runtime=, principal=)``); a delegated
      spec not submitted by the principal it is delegated to, or whose root's first record was not made by a
      verified principal other than its delegates; a spec that is not delegated, under a root whose first
      record names a registrant, from any principal but that registrant; and a spec whose root budget is spent;
    - an unknown mission of this tenant's record under the root (see below) at any step of the spec. The error
      names the mission ids; an operator resolves each with :func:`resolve_unknown_mission`.

    Each mission is created for ``tenant`` (and ``principal``) with ``selected_capability`` + ``bind_selected`` and
    ``allowed_capabilities`` = the bound capability, its undo and the compensation read-backs the step's grant
    covers (:func:`_read_back_runs`; the runtime checks every dispatch against it,
    forks included), ``policy_refs`` = the step class's permission, the spec's approval constraints, a ``Budget``
    share and the :data:`MISSION_TEMPLATE` template. Its inputs and its goal (which the approver sees) name the
    steps it depends on and their status.

    The submission record is the runtime's mission log. The goal ends with a tag (root, spec, step, original,
    budget cap) and a MAC over the tag and what ``MissionCreated`` records (tenant, capability,
    ``allowed_capabilities``, ``policy_refs``, constraints, budget). The MAC key is derived from the deployment's
    approval secret (``AGENTIC_OS_APPROVAL_SECRET``) and the tag names the key's id; a tag made with the previous
    secret (``AGENTIC_OS_DEAL_CLOSING_PREVIOUS_SECRET``) still verifies after a rotation. Only missions of the same
    tenant whose MAC verifies count as runs. A mission of the same tenant whose tag parses and that was bound but
    that no configured key verifies is unknown: it is not a run, and it blocks its step and its root's budget
    until an operator resolves it. From the runs:

    - a step (deal, kind, target) is never given another mission while any run of it succeeded, is in flight or
      ended COMPENSATION_FAILED; a retry re-creates only the steps whose runs all failed or were cancelled;
    - a not-yet-started run of this root whose dependency no longer succeeded is cancelled;
    - the budget given to the runs of a root (the spec, its retries and derived specs) never exceeds the cap set
      by the first submission under it: each spec divides what is left, or ``allot_usd`` if that is less
      (floored to a millionth), among the steps it still has to create. A run's share counts as spent even if it
      fails, so pass ``allot_usd`` to keep some back for retries.

    Returns the missions created by this call, in step order."""
    return _dispatch(spec, runtime, bind, first=True, allot_usd=allot_usd, tenant=tenant, principal=principal)


def advance_spec(spec: ClosePlanMissionSpec, runtime: MissionRuntimeLike, *,
                 bind: Optional[Mapping[str, str]], tenant: str = "", principal: Any = None) -> Tuple[Any, ...]:
    """Create the missions of a submitted spec's steps whose dependencies have all SUCCEEDED since the last call,
    and cancel any not-yet-started mission of the spec whose dependency no longer succeeded. Every rule of
    :func:`submit_spec` applies again; nothing already created is created twice. The spec must be exactly the
    one submitted: a changed spec is refused. Call it before running or approving a dependent mission."""
    return _dispatch(spec, runtime, bind, first=False, tenant=tenant, principal=principal)


def handoff(plan: DealClosePlan, runtime: Optional[MissionRuntimeLike] = None, *,
            grants: Optional[Sequence[str]], bind: Optional[Mapping[str, str]] = None,
            budget_usd: float = 5.0, tenant: str = "", principal: Any = None
            ) -> Tuple[Optional[ClosePlanMissionSpec], Tuple[Any, ...]]:
    """Return (spec, missions). ``grants`` is required (see :func:`to_mission_spec`); with a runtime, ``bind`` is
    required too (see :func:`submit_spec`). spec is None when the plan has no crossing steps; missions is empty
    in spec-only mode (no runtime attached) and holds only the missions that are ready now (the rest are created
    by :func:`advance_spec`). Never runs a mission."""
    spec = to_mission_spec(plan, grants=grants, budget_usd=budget_usd)
    if not spec.steps:
        return None, ()
    if runtime is None:
        return spec, ()
    return spec, submit_spec(spec, runtime, bind=bind, tenant=tenant, principal=principal)


__all__ = [
    "PlannedStep", "DealClosePlan", "compile_close_plan",
    "ClosePlanMissionSpec", "MissionRuntimeLike", "MISSION_TEMPLATE", "to_mission_spec", "handoff",
    "validate_spec", "retry_spec", "delegate_spec", "decompose_step", "submit_spec", "advance_spec",
    "SubmissionLedger", "ledger_for", "register_original", "resolve_unknown_mission", "PREVIOUS_SECRET_ENV",
]
