"""Execution Compiler — the PHYSICAL layer (logical plan -> physical plan). NO LLM.

Binds an ExecutionIntent to concrete capabilities (registry + cost model), orders them into an
ExecutionGraph, injects human/permission/guardrail decisions, assigns idempotency keys, and
validates every node's permissions against the mission's grants (FAIL CLOSED). Because it is
deterministic it is cheap, replayable and unit-testable — the whole point of the split. If the
model ever needs to run here, the layering has leaked: push the decision up into the intent.
"""
from __future__ import annotations

import hashlib
import re

from .context import BIND_CAPABILITY, ContextIntent, ContextRuntime
from .compensation import Reversibility, declared_undo, reversibility_of
from .grants import grant_set, missing as missing_grants, permits
from .types import (
    Mission, ExecutionIntent, ExecutionPlan, ExecutionGraph, Node, NodeCost, CapabilitySpec,
)


def _node_id(mission_id: str, revision: int, outcome: str) -> str:
    """Deterministic node id — so a graph RECOMPILED after a restart correlates with the
    event-sourced execution state (which is keyed by node id). Durability depends on this."""
    slug = re.sub(r"[^a-z0-9]+", "_", outcome.lower()).strip("_")[:32]
    return f"nd_{mission_id.split('_')[-1][:8]}_{revision}_{slug}"


class CompileError(Exception):
    """Raised when an intent cannot be compiled — no capability, or a permission is not granted."""


def _granted(mission: Mission) -> set[str]:
    return grant_set(mission.policy_refs)


def _permitted(cap: CapabilitySpec, granted: set[str]) -> bool:
    # the one grant rule (mission/grants.py): no grants, an undeclared permission or a '*' without the
    # development opt-in all refuse; a capability that declares no permission needs `capability:<name>`
    return permits(cap, granted)


def _assert_binding_does_not_widen(context, step, cap: CapabilitySpec, explicit: "str | None") -> None:
    """Whatever resolved the binding, a missing grant never changes WHAT runs (fail closed, independent of the Context
    Runtime implementation):

    * an explicitly bound step runs that capability or nothing;
    * a capability bound by similarity of the stated need (it does not declare the outcome) is never side-effecting;
    * when the grants withhold a registered provider of the outcome, the step binds only another declared provider, and
      never a side-effecting one in place of a read-only one.
    """
    if explicit and cap.name != explicit:
        raise CompileError(f"step '{step.outcome}' is bound to '{explicit}', which this mission may not use; "
                           f"it is not rebound to '{cap.name}'")
    declared = step.outcome in (cap.provides or [])
    if not declared and cap.side_effecting:
        raise CompileError(f"step '{step.outcome}' resolved to side-effecting '{cap.name}' by similarity of its need; "
                           "an effect runs only where a capability declares the outcome")
    reg = getattr(context, "registry", None)
    withheld_of = getattr(reg, "withheld_providers", None)
    withheld = withheld_of(step.outcome) if callable(withheld_of) else []
    if withheld and (not declared or (cap.side_effecting and not all(c.side_effecting for c in withheld))):
        raise CompileError(f"the provider(s) of '{step.outcome}' ({', '.join(c.name for c in withheld[:4])}) are not "
                           f"granted to this mission; '{cap.name}' does not stand in for them")


# Capability binding no longer lives here — it is a CONTEXT decision. The compiler states the need and
# the Context Runtime resolves it (which provider, over provides vs embedding discovery). See context.py.


def _idem(mission_id: str, revision: int, outcome: str) -> str:
    return hashlib.sha256(f"{mission_id}:{revision}:{outcome}".encode()).hexdigest()[:16]


def compile_intent(
    mission: Mission,
    intent: ExecutionIntent,
    context: ContextRuntime,
    revision: int = 1,
    reason: str = "initial",
    prefer: dict[str, str] | None = None,
) -> ExecutionPlan:
    if not hasattr(context, "resolve"):
        # tolerate a bare registry (tests / legacy callers) — wrap it in the default Context Runtime,
        # so binding still resolves through the CR door rather than the compiler reaching the registry.
        from .context import LocalContextRuntime
        context = LocalContextRuntime(context)
    granted = _granted(mission)
    # an intent's explicit bindings win over any caller/active-planner preference
    explicit = dict(getattr(intent, "bind", None) or {})
    prefer = {**(prefer or {}), **explicit}
    graph = ExecutionGraph()
    outcome_to_node: dict[str, str] = {}

    # First pass: bind every step to a capability + node. Binding is a CONTEXT decision — the compiler
    # states the need; the Context Runtime resolves which capability satisfies it.
    step_nodes: list[tuple] = []
    for step in intent.steps:
        bundle = context.resolve(ContextIntent(
            kind=BIND_CAPABILITY, need=step.need, outcome=step.outcome,
            prefer=prefer.get(step.outcome), mission=mission))
        cap = bundle.value
        if cap is None:
            why = getattr(getattr(bundle, "provenance", None), "reason", "") or ""
            raise CompileError(f"no capability provides outcome '{step.outcome}' (need: {step.need})"
                               + (f": {why}" if why and "not granted" in why else ""))
        _assert_binding_does_not_widen(context, step, cap, explicit.get(step.outcome))
        if not _permitted(cap, granted):
            raise CompileError(f"permission denied for '{cap.name}': missing grant(s) {missing_grants(cap, granted)}")
        # a node needs human approval if the capability demands it, or a constraint asks for review
        human = cap.approval_required or any("human" in c.lower() or "review" in c.lower()
                                             for c in step.constraints)
        node = Node(
            capability=cap.name, operator=cap.operator, produces=step.outcome,
            approval_required=human, side_effecting=cap.side_effecting, undo=declared_undo(cap),
            irreversible=reversibility_of(cap) is Reversibility.IRREVERSIBLE,
            # The sealed intent's verified fields, when there was one, under a
            # key of their own. Flat would collide: the second pass writes
            # `node.inputs[<upstream outcome>]`, so a field named after an
            # outcome would be overwritten by the world reference — two values
            # in one namespace, last writer wins, nothing recorded.
            inputs=({"intent": dict(intent.verified_fields)}
                    if getattr(intent, "verified_fields", None) else {}),
            idempotency_key=_idem(mission.id, revision, step.outcome),
            cost=NodeCost(usd=cap.cost.usd, latency_ms=cap.cost.latency_ms,
                          tokens=cap.cost.tokens, human_minutes=cap.cost.human_minutes),
            # carry the capability's declared concurrency safety semantics onto the node so the scheduler
            # can detect resource conflicts (additive — empty on caps that declare nothing)
            concurrency_mode=getattr(cap, "concurrency_mode", "") or "",
            concurrency_key=getattr(cap, "concurrency_key", "") or "",
            resource_keys=list(getattr(cap, "resource_keys", []) or []),
            max_parallelism=getattr(cap, "max_parallelism", None),
            intent_step_id=step.id,
        )
        node.id = _node_id(mission.id, revision, step.outcome)   # deterministic (restart-safe)
        graph.nodes.append(node)
        outcome_to_node[step.outcome] = node.id
        step_nodes.append((step, node))

    # Second pass: wire data dependencies from inputs_from (outcome -> node id).
    for step, node in step_nodes:
        for upstream_outcome in step.inputs_from:
            up = outcome_to_node.get(upstream_outcome)
            if up:
                node.depends_on.append(up)
            # inputs the node will read from world state at run time
            node.inputs[upstream_outcome] = {"$from_world": upstream_outcome}
        # carry the step's non-material (cosmetic) inputs onto the node, so belief-disagreement
        # gating stays material-only (cosmetic disagreement never blocks execution).
        node.cosmetic_inputs = list(step.cosmetic_inputs)

    _assert_acyclic(graph)
    return ExecutionPlan(mission_id=mission.id, intent_id=intent.id, graph=graph,
                         revision=revision, reason=reason)


def _assert_acyclic(graph: ExecutionGraph) -> None:
    indeg = {n.id: 0 for n in graph.nodes}
    for n in graph.nodes:
        for _ in n.depends_on:
            indeg[n.id] += 1
    ready = [nid for nid, d in indeg.items() if d == 0]
    seen = 0
    adj: dict[str, list[str]] = {n.id: [] for n in graph.nodes}
    for n in graph.nodes:
        for dep in n.depends_on:
            adj[dep].append(n.id)
    while ready:
        cur = ready.pop()
        seen += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
    if seen != len(graph.nodes):
        raise CompileError("execution graph has a cycle")
