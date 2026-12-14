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
only once every step it depends on has SUCCEEDED (:func:`advance_spec`), and a per-runtime submission ledger keeps
one spec from being submitted twice, a retry from re-running a step that succeeded or is still in flight, and
the missions of a spec, its retries and its derived specs from exceeding the spec's budget.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
import threading
import weakref
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from ..integrations.business.contracts import BusinessObject, Provenance
from ..priority_engine import Action, PriorityPolicy
from .authority import (
    ActionClass, ApprovalScope, AuthorityError, approval_scope_of, capability_class, capability_problems,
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
    ``delegate:<agent>``, ``decompose:<i>``); ``root`` identifies the original spec. Each step carries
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
    root: str = ""          # identity of the original spec; every spec derived from it shares it (budget, ledger)

    def __post_init__(self) -> None:
        for name in ("constraints", "policy_refs", "grants", "lineage"):
            object.__setattr__(self, name, _tuple(getattr(self, name)))
        steps = _tuple(self.steps)
        if isinstance(steps, tuple):
            steps = tuple(_FrozenStep(st) if isinstance(st, Mapping) else st for st in steps)
        object.__setattr__(self, "steps", steps)


class MissionRuntimeLike(Protocol):
    registry: Any          # the capability registry the runtime plans over (``all()``, ``get(name)``)

    def create_mission(self, goal: str, *, constraints: list | None = ...,
                       policy_refs: list | None = ..., budget: Any | None = ...,
                       template: str | None = ..., inputs: dict | None = ...,
                       selected_capability: str = ..., bind_selected: bool = ...,
                       allowed_capabilities: list | None = ...) -> Any: ...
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


def _root_of(deal_ref: str, goal: str, autonomy: str, steps: Sequence[Mapping[str, Any]], grants: Sequence[str],
             budget: float) -> str:
    canonical = json.dumps({"deal": deal_ref, "goal": goal, "autonomy": autonomy, "grants": list(grants),
                            "budget": budget,
                            "steps": [[st.get("kind"), st.get("target"), st.get("action_class"),
                                       list(st.get("depends_on", ()))] for st in steps]},
                           sort_keys=True, separators=(",", ":"))
    return "dcs_" + hashlib.sha256(canonical.encode()).hexdigest()[:24]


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
    - every ``depends_on`` lists earlier steps only (so the order is acyclic); the spec has a root, and an
      original spec's root is the digest of its content (so the same spec always has the same root).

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
    if spec.attempt == 1 and not spec.lineage and spec.root != _root_of(
            spec.deal_ref, spec.goal, autonomy.name, [{**dict(st), "depends_on": d} for st, d in zip(spec.steps, deps)],
            grants, budget):
        raise AuthorityError("an original spec's root must be the digest of its content; build specs with "
                             "to_mission_spec")
    return ClosePlanMissionSpec(goal=spec.goal, deal_ref=spec.deal_ref, constraints=constraints,
                                steps=tuple({**dict(st), "depends_on": d} for st, d in zip(spec.steps, deps)),
                                policy_refs=policy_refs, grants=grants, budget_usd=budget, autonomy=autonomy.name,
                                delegate=spec.delegate, attempt=spec.attempt, lineage=spec.lineage, root=spec.root)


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
                                root=_root_of(plan.deal_ref, goal, plan.autonomy.name, steps, granted, budget))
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
    approval constraints. The delegate's own authority is not consulted: it can only receive less. The agent
    name must be well formed and differ from the current delegate."""
    agent = _check_agent(to_agent)
    if agent == parent.delegate:
        raise AuthorityError(f"{agent!r} already holds this spec")
    return _derive(parent, steps=parent.steps, grants=grants, budget_usd=budget_usd, constraints=constraints,
                   lineage=f"delegate:{agent}", delegate=agent)


def decompose_step(parent: ClosePlanMissionSpec, index: int, sub_steps: Sequence[Mapping[str, Any]], *,
                   grants: Optional[Sequence[str]] = None, budget_usd: Optional[float] = None,
                   constraints: Sequence[str] = ()) -> ClosePlanMissionSpec:
    """Replace ``parent.steps[index]`` with ``sub_steps`` (each a mapping with at least ``kind``); the other steps
    stay. Each sub-step takes the stronger of its own kind's class and the parent step's class; a sub-step that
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
        own = classify(sub.get("kind"))
        if "action_class" in sub and parse_class(sub["action_class"]) < parent_cls:
            raise AuthorityError(f"sub-step {sub.get('kind')!r} cannot be reclassified below "
                                 f"{parent_cls.token}, the class of the step it decomposes")
        declared = parse_class(sub["action_class"]) if "action_class" in sub else parent_cls
        cls = max(own, parent_cls, declared)
        out.append(_step_dict(_kind_value(sub.get("kind")), str(sub.get("target", origin.get("target", ""))),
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
_SUCCEEDED = "succeeded"


def _state(mission: Any) -> str:
    st = getattr(mission, "state", None)
    return str(getattr(st, "value", st) or "")


@dataclass
class _RootRecord:
    budget: float                                   # the root spec's budget: the cap for everything derived
    spent: float = 0.0                              # budget given to missions so far (reserved, not consumed)
    submitted: set = field(default_factory=set)     # (attempt, lineage) of every spec submitted under the root
    shares: Dict[Tuple[int, Tuple[str, ...]], float] = field(default_factory=dict)
    runs: Dict[Tuple[str, str], List[Any]] = field(default_factory=dict)   # (kind, target) -> missions, in order
    created_by: Dict[int, Tuple[int, Tuple[str, ...]]] = field(default_factory=dict)   # id(mission) -> spec


class SubmissionLedger:
    """What has been submitted, per spec root: the missions created for each step and the budget given to them.
    One ledger belongs to one runtime (see :func:`ledger_for`); every submission to that runtime goes through it.
    It lives as long as the runtime object: after a process restart the runtime's own event log still has the
    missions, but this ledger starts empty."""

    def __init__(self) -> None:
        self._roots: Dict[str, _RootRecord] = {}
        self._lock = threading.RLock()

    def record(self, root: str) -> Optional[_RootRecord]:
        return self._roots.get(root)

    def missions(self, root: str) -> Dict[Tuple[str, str], Tuple[Any, ...]]:
        rec = self._roots.get(root)
        return {k: tuple(v) for k, v in (rec.runs if rec else {}).items()}

    def spent(self, root: str) -> float:
        rec = self._roots.get(root)
        return rec.spent if rec else 0.0


_LEDGERS: "weakref.WeakKeyDictionary[Any, SubmissionLedger]" = weakref.WeakKeyDictionary()
_LEDGERS_LOCK = threading.Lock()


def ledger_for(runtime: Any) -> SubmissionLedger:
    """The submission ledger of ``runtime`` (created on first use). A runtime that cannot carry one is refused."""
    with _LEDGERS_LOCK:
        try:
            led = _LEDGERS.get(runtime)
            if led is None:
                led = _LEDGERS[runtime] = SubmissionLedger()
        except TypeError:
            raise AuthorityError("the runtime cannot carry a submission ledger; refusing to submit") from None
        return led


def _supports_allowed_capabilities(runtime: Any) -> bool:
    """Feature-detect the runtime's ``allowed_capabilities`` (an explicit parameter of ``create_mission``, not a
    ``**kwargs`` catch-all), which restricts every dispatch of the mission, forks included, to the listed names."""
    try:
        param = inspect.signature(runtime.create_mission).parameters.get("allowed_capabilities")
    except (AttributeError, TypeError, ValueError):
        return False
    return param is not None and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                                inspect.Parameter.KEYWORD_ONLY)


def _checked_binding(v: ClosePlanMissionSpec, registry: Any, bind: Mapping[str, str]) -> List[Tuple[str, List[str], Tuple[str, ...]]]:
    """For each step: (capability, allowed capabilities, policy_refs). Refuses a binding that does not declare
    exactly the step's class permission, an undo that does not, and declarations that do not bound the
    mission (defence in depth: the runtime's ``allowed_capabilities`` is what enforces the restriction)."""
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
        undo = getattr(cap, "undo", None)
        if undo:    # the runtime resolves a compensating capability outside the mission's scoping: check it here
            ucap = registry.get(undo)
            if ucap is None or capability_class(ucap) is None or capability_class(ucap) > cls \
                    or not all(p in refs for p in (ucap.permissions or ())):
                raise AuthorityError(f"capability {name!r} compensates with {undo!r}, which does not declare "
                                     f"{list(refs)}")
            allowed.append(undo)
        problems = capability_problems(caps, refs)
        if problems:
            raise AuthorityError("capability declarations do not bound this mission: " + "; ".join(problems))
        out.append((name, allowed, refs))
    return out


def _dispatch(spec: ClosePlanMissionSpec, runtime: Any, bind: Optional[Mapping[str, str]], *, first: bool,
              allot_usd: Optional[float] = None) -> Tuple[Any, ...]:
    v = validate_spec(spec)
    cap = None if allot_usd is None else _check_budget(allot_usd)
    if not v.steps:
        raise AuthorityError("a spec with no steps creates no mission")
    if bind is None or not isinstance(bind, Mapping):
        raise AuthorityError("bind must map each step kind to the capability that performs it")
    if not _supports_allowed_capabilities(runtime):
        raise AuthorityError("the runtime cannot restrict a mission to its bound capability "
                             "(create_mission has no allowed_capabilities); refusing to submit")
    registry = getattr(runtime, "registry", None)
    if registry is None or not callable(getattr(registry, "all", None)) or not callable(getattr(registry, "get", None)):
        raise AuthorityError("the runtime's capability registry cannot be inspected; refusing to submit")
    bound = _checked_binding(v, registry, bind)
    ledger = ledger_for(runtime)
    key_of = [(st["kind"], str(st.get("target", ""))) for st in v.steps]
    this = (v.attempt, v.lineage)
    from ..mission.types import Budget  # noqa: PLC0415 — keep the import of the kernel at the boundary

    with ledger._lock:
        rec = ledger._roots.get(v.root)
        if first:
            if rec is not None and this in rec.submitted:
                raise AuthorityError("this spec was already submitted; use advance_spec, or retry_spec after a "
                                     "failure")
            if rec is None:            # a derived spec submitted first caps the root at its own (smaller) budget
                rec = ledger._roots[v.root] = _RootRecord(budget=v.budget_usd)
        elif rec is None or this not in rec.submitted:
            raise AuthorityError("advance_spec needs a spec that was submitted with submit_spec")

        def latest(key):
            runs = rec.runs.get(key)
            return runs[-1] if runs else None

        def done(i):
            m = latest(key_of[i])
            return m is not None and _state(m) == _SUCCEEDED

        def needs_mission(i):
            # never re-run a step that succeeded or is still in flight; a step that failed is re-run only by a
            # different spec (a retry or a derived spec), never twice by the same one
            m = latest(key_of[i])
            if m is None:
                return True
            st = _state(m)
            if st == _SUCCEEDED or st in _IN_FLIGHT:
                return False
            return rec.created_by.get(id(m)) != this

        pending = [i for i in range(len(v.steps)) if needs_mission(i)]
        if this not in rec.shares:
            remaining = rec.budget - rec.spent
            allot = min(v.budget_usd, remaining, v.budget_usd if cap is None else cap)
            share = math.floor(allot / max(len(pending), 1) * 1e6) / 1e6 if pending else 0.0
            if pending and share <= 0:
                raise AuthorityError(f"the spec's budget is spent ({rec.spent} of {rec.budget})")
            rec.shares[this] = share
        share = rec.shares[this]
        rec.submitted.add(this)

        created = []
        for i in pending:
            step = v.steps[i]
            if not all(done(d) for d in step.get("depends_on", ())):
                continue                                         # created by advance_spec once its deps succeed
            if rec.spent + share > rec.budget + 1e-9:
                raise AuthorityError(f"creating step {i} would exceed the spec's budget ({rec.budget})")
            name, allowed, refs = bound[i]
            deps = [{"step": d, "kind": v.steps[d]["kind"], "target": v.steps[d].get("target", ""),
                     "status": _state(latest(key_of[d]))} for d in step.get("depends_on", ())]
            after = "; ".join(f"step {x['step']} {x['kind']} {x['status']}" for x in deps) or "nothing"
            goal = (f"{v.goal}: step {i} {step['kind']} ({step['action_class']}) — depends on {after}")
            mission = runtime.create_mission(
                goal, constraints=list(v.constraints), policy_refs=list(refs), budget=Budget(usd=share),
                template=MISSION_TEMPLATE, selected_capability=name, bind_selected=True,
                allowed_capabilities=list(allowed),
                inputs={"deal_ref": v.deal_ref, "target": str(step.get("target", "")),
                        "verify": str(step.get("verify", "")), "action_class": step["action_class"],
                        "spec_root": v.root, "step": i, "depends_on": deps})
            recorded = getattr(mission, "allowed_capabilities", None)
            if recorded is not None and sorted(recorded) != sorted(allowed):
                cancel = getattr(runtime, "cancel_mission", None)
                if callable(cancel) and getattr(mission, "id", None):
                    cancel(mission.id, reason="deal closing: allowed_capabilities not recorded as requested")
                raise AuthorityError(f"the runtime recorded allowed_capabilities {recorded!r}, not {allowed!r}")
            rec.created_by[id(mission)] = this
            rec.spent += share
            rec.runs.setdefault(key_of[i], []).append(mission)
            created.append(mission)
        return tuple(created)


def submit_spec(spec: ClosePlanMissionSpec, runtime: MissionRuntimeLike, *,
                bind: Optional[Mapping[str, str]], allot_usd: Optional[float] = None) -> Tuple[Any, ...]:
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
    - the same spec submitted twice, and a spec whose root budget is spent.

    Each mission is created with ``selected_capability`` + ``bind_selected`` and ``allowed_capabilities`` = the
    bound capability and its undo (the runtime checks every dispatch against it, forks included),
    ``policy_refs`` = the step class's permission, the spec's approval constraints, a ``Budget`` share and the
    :data:`MISSION_TEMPLATE` template. Its inputs and its goal (which the approver sees) name the steps it
    depends on and their status. A step is never re-run while an earlier mission for it succeeded or is in
    flight; a retry re-creates only the steps whose missions failed or were cancelled. The budget given to the
    missions of a root (the spec, its retries and derived specs) never exceeds the root spec's budget: each spec
    divides what is left, or ``allot_usd`` if that is less (floored to a millionth), among the steps it still has
    to create. A mission's share counts as spent even if it fails, so a spec submitted with all of its budget
    leaves nothing for a retry: pass ``allot_usd`` to keep some back.

    Returns the missions created by this call, in step order."""
    return _dispatch(spec, runtime, bind, first=True, allot_usd=allot_usd)


def advance_spec(spec: ClosePlanMissionSpec, runtime: MissionRuntimeLike, *,
                 bind: Optional[Mapping[str, str]]) -> Tuple[Any, ...]:
    """Create the missions of a submitted spec's steps whose dependencies have all SUCCEEDED since the last call.
    Every rule of :func:`submit_spec` applies again; nothing already created is created twice."""
    return _dispatch(spec, runtime, bind, first=False)


def handoff(plan: DealClosePlan, runtime: Optional[MissionRuntimeLike] = None, *,
            grants: Optional[Sequence[str]], bind: Optional[Mapping[str, str]] = None,
            budget_usd: float = 5.0) -> Tuple[Optional[ClosePlanMissionSpec], Tuple[Any, ...]]:
    """Return (spec, missions). ``grants`` is required (see :func:`to_mission_spec`); with a runtime, ``bind`` is
    required too (see :func:`submit_spec`). spec is None when the plan has no crossing steps; missions is empty
    in spec-only mode (no runtime attached) and holds only the missions that are ready now (the rest are created
    by :func:`advance_spec`). Never runs a mission."""
    spec = to_mission_spec(plan, grants=grants, budget_usd=budget_usd)
    if not spec.steps:
        return None, ()
    if runtime is None:
        return spec, ()
    return spec, submit_spec(spec, runtime, bind=bind)


__all__ = [
    "PlannedStep", "DealClosePlan", "compile_close_plan",
    "ClosePlanMissionSpec", "MissionRuntimeLike", "MISSION_TEMPLATE", "to_mission_spec", "handoff",
    "validate_spec", "retry_spec", "delegate_spec", "decompose_step", "submit_spec", "advance_spec",
    "SubmissionLedger", "ledger_for",
]
