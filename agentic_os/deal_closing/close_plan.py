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

Authority is never implicit. A handoff needs an explicit grant for the class of every step it carries (no
wildcard, no "no grants means everything"), and the mission constraints are at least the floor of every class
present: a binding commitment always carries ``approval:all``. Retries (:func:`retry_spec`), delegation
(:func:`delegate_spec`) and decomposition (:func:`decompose_step`) derive a child spec that holds at most the
parent's grants and budget and at least the parent's approval constraints; a decomposed sub-step keeps at least
the class of the step it came from. :func:`submit_spec` re-checks every invariant at the boundary, so a spec
edited or built by hand cannot cross with more authority than it states.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from ..integrations.business.contracts import BusinessObject, Provenance
from ..priority_engine import Action, PriorityPolicy
from .authority import (
    ActionClass, ApprovalScope, AuthorityError, approval_scope_of, check_step, classify, gate_disposition,
    parse_class, policy_for, validate_grants,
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
@dataclass(frozen=True)
class ClosePlanMissionSpec:
    """The serializable handoff from the Close Plan to the Mission Runtime. ``constraints`` are approval tokens
    the runtime enforces; ``policy_refs`` are the explicit grants (never a wildcard); ``steps`` list each
    crossing action with its target, verification, action class, required grant and class approval floor.
    ``lineage`` records how a derived spec was made (``retry``, ``delegate:<agent>``, ``decompose:<i>``)."""
    goal: str
    deal_ref: str
    constraints: Tuple[str, ...] = ()
    steps: Tuple[Mapping[str, Any], ...] = ()
    policy_refs: Tuple[str, ...] = ()
    budget_usd: float = 5.0
    autonomy: str = ""
    delegate: str = ""
    attempt: int = 1
    lineage: Tuple[str, ...] = ()


class MissionRuntimeLike(Protocol):
    def create_mission(self, goal: str, *, constraints: list | None = ...,
                       policy_refs: list | None = ..., budget: Any | None = ...,
                       template: str | None = ...) -> Any: ...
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


def validate_spec(spec: ClosePlanMissionSpec) -> ClosePlanMissionSpec:
    """Re-check every authority invariant of a spec: grants valid and explicit (no wildcard), every step
    classified (unknown refused), no step declared weaker than its kind, every step's class grant held, the
    constraints meet every class floor, and the budget is not negative. Returns the spec or raises."""
    grants = validate_grants(spec.policy_refs)
    if spec.budget_usd < 0:
        raise AuthorityError("budget must not be negative")
    for step in spec.steps:
        check_step(step, grants, spec.constraints)
    return spec


def to_mission_spec(plan: DealClosePlan, *, grants: Optional[Sequence[str]],
                    budget_usd: float = 5.0) -> ClosePlanMissionSpec:
    """Translate a Close Plan into a Mission spec. Only PREPARE/REQUEST_APPROVAL/EXECUTE steps cross (RECORD and
    RECOMMEND never create mission work, NO_ACTION never crosses). ``grants`` is required and explicit: every
    crossing step needs its class grant (``deal_closing:<class>``) or the whole handoff is refused. Approval
    constraints are the stronger of the autonomy level's floor and every crossing class's floor."""
    granted = validate_grants(grants)
    crossing = [s for s in plan.steps
                if s.action.kind is not InterventionKind.NO_ACTION
                and s.disposition in (ActionDisposition.PREPARE, ActionDisposition.REQUEST_APPROVAL,
                                      ActionDisposition.EXECUTE)]
    steps = []
    for s in crossing:
        cls = classify(s.action.kind)       # recomputed: a PlannedStep's own field is not trusted
        if s.action_class is not None and s.action_class > cls:
            cls = s.action_class            # a stronger class recorded on the step is kept, never a weaker one
        steps.append(_step_dict(s.action.kind.value, s.action.target_condition, cls,
                                authority=s.action.authority().name, disposition_=s.disposition.value,
                                verify=s.action.verification_condition))
    constraints = _constraints_for((), (parse_class(st["action_class"]) for st in steps),
                                   floor=_autonomy_scope(plan.autonomy))
    goal = f"Advance deal {plan.deal_ref} ({plan.methodology}, stage {plan.derived_stage or 'unknown'})"
    spec = ClosePlanMissionSpec(goal=goal, deal_ref=plan.deal_ref, constraints=constraints, steps=tuple(steps),
                                policy_refs=granted, budget_usd=budget_usd, autonomy=plan.autonomy.name)
    return validate_spec(spec)


def _child_grants(parent: ClosePlanMissionSpec, grants: Optional[Sequence[str]]) -> Tuple[str, ...]:
    if grants is None:
        return validate_grants(parent.policy_refs)
    child = validate_grants(grants)
    extra = [g for g in child if g not in parent.policy_refs]
    if extra:
        raise AuthorityError(f"a derived spec cannot hold grants its parent does not: {extra}")
    return child


def _child_budget(parent: ClosePlanMissionSpec, budget_usd: Optional[float]) -> float:
    if budget_usd is None:
        return parent.budget_usd
    if budget_usd > parent.budget_usd:
        raise AuthorityError(f"a derived spec cannot have a larger budget ({budget_usd}) than its parent "
                             f"({parent.budget_usd})")
    return budget_usd


def _derive(parent: ClosePlanMissionSpec, *, steps: Sequence[Mapping[str, Any]], grants: Optional[Sequence[str]],
            budget_usd: Optional[float], constraints: Sequence[str], lineage: str, **changes: Any
            ) -> ClosePlanMissionSpec:
    validate_spec(parent)
    extra = [c for c in constraints if not isinstance(c, str) or not c.startswith("approval:")]
    if extra:
        raise AuthorityError(f"a derived spec may only add approval constraints, not {extra}")
    child_constraints = _constraints_for((*parent.constraints, *constraints),
                                         (parse_class(st.get("action_class")) for st in steps))
    child = replace(parent, steps=tuple(dict(st) for st in steps), policy_refs=_child_grants(parent, grants),
                    budget_usd=_child_budget(parent, budget_usd), constraints=child_constraints,
                    lineage=(*parent.lineage, lineage), **changes)
    return validate_spec(child)


def retry_spec(parent: ClosePlanMissionSpec, *, grants: Optional[Sequence[str]] = None,
               budget_usd: Optional[float] = None, constraints: Sequence[str] = ()) -> ClosePlanMissionSpec:
    """A retry of ``parent``: the same steps, at most the parent's grants and budget, at least its approval
    constraints. A retry that asks for more is refused."""
    return _derive(parent, steps=parent.steps, grants=grants, budget_usd=budget_usd, constraints=constraints,
                   lineage="retry", attempt=parent.attempt + 1)


def delegate_spec(parent: ClosePlanMissionSpec, *, to_agent: str, grants: Optional[Sequence[str]] = None,
                  budget_usd: Optional[float] = None, constraints: Sequence[str] = ()) -> ClosePlanMissionSpec:
    """Hand ``parent`` to another agent with the same or narrower grants and budget and the same or stronger
    approval constraints. The delegate's own authority is not consulted: it can only receive less."""
    if not isinstance(to_agent, str) or not to_agent.strip():
        raise AuthorityError("delegation needs a named agent")
    return _derive(parent, steps=parent.steps, grants=grants, budget_usd=budget_usd, constraints=constraints,
                   lineage=f"delegate:{to_agent}", delegate=to_agent)


def decompose_step(parent: ClosePlanMissionSpec, index: int, sub_steps: Sequence[Mapping[str, Any]], *,
                   grants: Optional[Sequence[str]] = None, budget_usd: Optional[float] = None,
                   constraints: Sequence[str] = ()) -> ClosePlanMissionSpec:
    """Decompose ``parent.steps[index]`` into ``sub_steps`` (each a mapping with at least ``kind``). Each sub-step
    takes the stronger of its own kind's class and the parent step's class; a sub-step that declares a weaker
    ``action_class`` than the parent step is refused, as is an unknown kind. Grants, budget and approval
    constraints follow the same rules as :func:`retry_spec`; a sub-step that needs a class grant the parent
    does not hold is refused."""
    if not 0 <= index < len(parent.steps):
        raise AuthorityError(f"no step {index} to decompose")
    if not sub_steps:
        raise AuthorityError("a decomposition needs at least one sub-step")
    origin = parent.steps[index]
    parent_cls = parse_class(origin.get("action_class"))
    out = []
    for sub in sub_steps:
        own = classify(sub.get("kind"))
        if "action_class" in sub and parse_class(sub["action_class"]) < parent_cls:
            raise AuthorityError(f"sub-step {sub.get('kind')!r} cannot be reclassified below "
                                 f"{parent_cls.token}, the class of the step it decomposes")
        declared = parse_class(sub["action_class"]) if "action_class" in sub else parent_cls
        cls = max(own, parent_cls, declared)
        out.append(_step_dict(str(_kind_value(sub.get("kind"))), str(sub.get("target", origin.get("target", ""))),
                              cls, authority=str(origin.get("authority", "")),
                              disposition_=str(origin.get("disposition", "")),
                              verify=str(sub.get("verify", origin.get("verify", ""))),
                              decomposed_from=index))
    return _derive(parent, steps=out, grants=grants, budget_usd=budget_usd, constraints=constraints,
                   lineage=f"decompose:{index}")


def _kind_value(kind: Any) -> str:
    return kind.value if isinstance(kind, InterventionKind) else str(kind)


def submit_spec(spec: ClosePlanMissionSpec, runtime: MissionRuntimeLike) -> Any:
    """Create the mission for a (possibly derived) spec after re-checking every authority invariant."""
    validate_spec(spec)
    if not spec.steps:
        raise AuthorityError("a spec with no steps creates no mission")
    return runtime.create_mission(spec.goal, constraints=list(spec.constraints),
                                  policy_refs=list(spec.policy_refs), budget=spec.budget_usd)


def handoff(plan: DealClosePlan, runtime: Optional[MissionRuntimeLike] = None, *,
            grants: Optional[Sequence[str]], budget_usd: float = 5.0
            ) -> Tuple[Optional[ClosePlanMissionSpec], Any]:
    """Return (spec, mission). ``grants`` is required (see :func:`to_mission_spec`). spec is None when the plan
    has no crossing steps; mission is None in spec-only mode (no runtime attached). Never auto-runs — the
    runtime enforces the approval constraints."""
    spec = to_mission_spec(plan, grants=grants, budget_usd=budget_usd)
    if not spec.steps:
        return None, None
    if runtime is None:
        return spec, None
    return spec, submit_spec(spec, runtime)


__all__ = [
    "PlannedStep", "DealClosePlan", "compile_close_plan",
    "ClosePlanMissionSpec", "MissionRuntimeLike", "to_mission_spec", "handoff",
    "validate_spec", "retry_spec", "delegate_spec", "decompose_step", "submit_spec",
]
