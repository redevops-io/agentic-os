"""Mission Runtime — the kernel state machine ("what's running now?").

Ties the layers together over the event-sourced world-state blackboard:

    plan (planner -> intent -> compiler -> graph) -> simulate (gate on budget)
      -> run: scheduler picks ready nodes -> executor runs them -> world state updated
      -> human gates park the mission (resume on approve) -> failures compensate (sagas)
      -> outcome event -> reflection -> learning.

`run()` is RESUMABLE: all execution state lives in the event log, so a fresh runtime built on
the same EventStore can `rehydrate()` and continue exactly where a crash left off. That is the
durability guarantee — the in-process stand-in for Dagster.

`rehydrate()` is EXACT REPLAY (v0.2.x): it recompiles the deterministic plan pinned to the mission's
original evidence identity and VERIFIES it reproduces the sealed plan fingerprint + ContextEpoch,
failing closed (`ReplayError`) on drift — it reconstructs/verifies the decision path, it does not
execute. To plan against *current* evidence instead, use the explicit `re_evaluate()`.
"""
from __future__ import annotations

import copy
import os
import re
import threading
import time
from dataclasses import replace
from typing import Any

from .approval import is_approval_key, strip_approval_keys
from . import belief, cost as costmod
from .compiler import compile_intent, CompileError
from .compensation import cleanup_without_human_problems, declared_undo, coerce as coerce_compensation, fold_compensation, summarize as _summ_comp, strict_undo_targets, validate_plan_compensation
from .context import LocalContextRuntime, ContextIntent, CHECK_POLICY, RESOLVE_BELIEF
from .lifecycle import LifecycleRegistry, MissionStarted, GateReached, MissionFinished
from .evidence import EvidenceLog
from .executor import Executor, OperatorError
from .learning import LearningRouter, reflect
from .governance import GovernanceLog
from .learners import LearningStack
from .plan_select import ActivePlanner
from .planner import Planner, TemplatePlanner
from .resource_scheduler import CrossMissionScheduler, ResourceRequest, estimate_demand
from .policy_decision import PolicyDecisionPlane
from .registry import CapabilityRegistry, PolicyScopedRegistry
from .scheduler import TopoScheduler, SchedulePolicy
from .simulator import simulate
from .store import EventStore, WorldState, MissionRepository
from .verify import CompositeVerifier, is_staged, needs_verification, result_failed
from .types import (
    Mission, MissionState, ExecutionPlan, HumanTask, MissionOutcomeEvent, NodeState,
    VerificationDecision, VerificationResult, Budget, new_id, now, to_jsonable,
)
from .context_view import epoch_from_refs, plan_fingerprint
from .policy import MissionPolicy
from .authority import SelectorError
from .authority_policy import AuthorityTestPolicy
from .integrity import IntegrityError, LogIntegrityError, LogUnverifiedError, require_integrity
from .principal import ALL_TENANTS, AuthenticatedPrincipal, PrincipalError, PrincipalRequired, default_issuer

import hashlib as _hashlib
import json as _json
import time as _time

_TERMINAL = {NodeState.DONE, NodeState.SKIPPED, NodeState.COMPENSATED}
def _wall() -> float:
    """Wall-clock seconds (module-level so tests can move time)."""
    return _time.time()


class StaleExecution(RuntimeError):
    """An executor reports that it lost its claim on a step (a newer generation exists) before it could record its answer. Whatever it
    sent is evidence of a possible duplicate effect, never the step's outcome (see ``MissionRuntime._fail_node``)."""
    stale_generation = True
    not_applied = False


class ResumeNotAuthorized(PermissionError):
    """Execution was attempted on a mission whose state was RECONSTRUCTED from the log (replay) without a current
    resume/re-execute authorization. Raised at the lowest execution layer, before any tool is called or event written."""


class ResumeNotNeeded(RuntimeError):
    """A resume was asked for a mission that has nothing to resume: it was not rebuilt from the log (it is live in this process), or
    it has finished."""


class ResumeDriveFailed(RuntimeError):
    """``resume_mission`` opened the grant and driving the mission then failed. The grant was withdrawn, so a new resume starts fresh;
    ``sent`` lists the steps dispatched before the failure (a new resume parks any of them without an outcome for reconciliation)."""

    def __init__(self, message: str, sent: "list[str]") -> None:
        super().__init__(message)
        self.sent = list(sent)


class ReplanRefused(RuntimeError):
    """A new plan revision was refused because a step of the mission was sent and has no recorded outcome. A revision gives its steps
    new ids, so the unresolved attempt would no longer block them and the step would be sent again."""


class CompensationNotAuthorized(PermissionError):
    """An operator asked to compensate a mission's applied steps without the ``mission.<scope>.compensate`` permission."""


class _OperatorCompensation:
    """The authority of an explicit operator compensation: an authenticated principal and, when a ceiling is given, its
    ``mission.<scope>.compensate`` permission, both read again each time a step's undo is about to run. Without a ceiling the
    caller (an authenticated control-plane route) has already applied its own role rules."""

    def __init__(self, principal, ceiling, scope: str) -> None:
        self.principal, self.ceiling, self.scope = principal, ceiling, scope

    def decide(self, rt, m, node):
        from .authority import Decision, Verdict  # noqa: PLC0415
        basis = f"operator:{getattr(self.principal, 'id', '')}"
        if not rt.principal_verifier().verify(self.principal):
            return Decision(Verdict.DENY, "operator_not_authenticated", "the operator's principal is not authenticated"), basis
        if self.ceiling is not None:
            from ..evidence_query.authz import allowed  # noqa: PLC0415
            if not allowed(self.ceiling, self.principal, rt._compensate_permission(self.scope)):
                return Decision(Verdict.DENY, "operator_not_authorized", f"the operator lacks {rt._compensate_permission(self.scope)}"), basis
        return Decision(Verdict.ALLOW, "operator", f"explicit compensation by {getattr(self.principal, 'id', '')}"), basis


class ServiceResume:
    """EXPLICIT configuration for unattended resume: the service principal a process runs as when it rehydrates a mission and
    drives it without a human present (boot, goal loop, the revenue runner, the billing decision hand-off). It is NEVER a default:
    a runtime constructed without it refuses to run any rehydrated mission (``ResumeNotAuthorized``), and ``rehydrate_for_service``
    then only restores the mission read-only. ``principal`` must hold ``evidence.<scope>.resume`` (``scope`` = the mission's tenant id)
    on ``ceiling`` (a permission-plane ceiling, see ``evidence_query.authz``); every use is on the log (``ReplayAuthorized`` with the
    actor, or ``ReplayRefused``). It never satisfies ``reexecute`` and never stands in for a human approval: nodes behind a gate still
    need a currently valid, bound approval."""

    def __init__(self, principal, ceiling) -> None:
        if principal is None or ceiling is None:
            raise ValueError("a service resume needs both a principal and a permission ceiling")
        if not isinstance(principal, AuthenticatedPrincipal):
            raise ValueError("a service resume needs an authenticated principal (issued by the authentication layer, "
                             "see mission/principal.py), not a bare identity")
        self.principal, self.ceiling = principal, ceiling

#: DEFAULT business value (USD) per mission kind — the fallback only. The effective value is resolved by
#: :func:`business_value_for` from, in order: the runtime's ``business_values`` map, the mission's own
#: ``inputs["business_value_usd"]``, a registered app's ``OutcomeKind.value_usd`` (matching ``key``), the
#: ``$AGENTIC_OS_BUSINESS_VALUE`` JSON config, and only then these constants.
_BUSINESS_VALUE = {"onboarding": 100.0, "invoice_recovery": 250.0}


def business_value_for(kind: str, mission=None, *, overrides=None, registry=None) -> float:
    """Realized business value (USD) for a successfully completed mission of ``kind``. Metadata wins over
    the hard-coded defaults; see :data:`_BUSINESS_VALUE` for the resolution order."""
    import json as _json
    import os as _os2

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    if overrides and kind in overrides and _num(overrides[kind]) is not None:
        return _num(overrides[kind])
    inputs = getattr(mission, "inputs", None) or {}
    if _num(inputs.get("business_value_usd")) is not None:
        return _num(inputs["business_value_usd"])
    try:                                   # app_kit OutcomeKind metadata (value_usd, when an app declares it)
        from agentic_os.app_kit.boot import default_registry
        for app in (registry if registry is not None else default_registry()):
            for ok in app.manifest.outcome_kinds:
                v = _num(getattr(ok, "value_usd", None))
                if ok.key == kind and v is not None:
                    return v
    except Exception:                      # metadata is best-effort; never block outcome emission
        pass
    raw = _os2.environ.get("AGENTIC_OS_BUSINESS_VALUE", "").strip()
    if raw:
        try:
            cfg = _json.loads(raw)
            if isinstance(cfg, dict) and _num(cfg.get(kind)) is not None:
                return _num(cfg[kind])
        except ValueError:
            pass
    return _BUSINESS_VALUE.get(kind, 0.0)


def _approval_ttl_s() -> float:
    """Seconds a parked human gate stays approvable (AGENTIC_OS_APPROVAL_TTL_S; 0/unset = no limit). Production
    deployments should set it (for example 86400): a stale 'yes' to a situation that has changed is not consent."""
    try:
        return max(0.0, float(os.environ.get("AGENTIC_OS_APPROVAL_TTL_S", "0") or 0))
    except ValueError:
        return 0.0


class ApprovalError(ValueError):
    """/approve refused: terminal mission or a node that has no pending approval (routes map it to 409)."""


class CeilingHeld(ApprovalError):
    """/approve refused because one of the owner's envelope ceilings is full: an approval never raises a ceiling, so it could not run
    the step. Nothing is recorded; the step keeps waiting. ``ceiling`` is what :meth:`AuthorityGuard.full_ceiling` found."""

    def __init__(self, capability: str, ceiling: dict):
        self.ceiling = dict(ceiling)
        super().__init__(f"{ceiling_message(capability, ceiling)} The approval was not recorded.")


def ceiling_message(capability: str, ceiling: dict) -> str:
    """What a step held by an envelope ceiling says, in the waiting prompt and in the /approve refusal: which ceiling, how full,
    and the two ways out. Approval is not one of them."""
    return (f"'{capability}' is held by the owner's {ceiling['label']} ceiling ({ceiling['counter']}: {ceiling['used']:g} of "
            f"{ceiling['limit']:g} used, this step needs {ceiling['needed']:g}). An approval cannot raise the ceiling, so it cannot "
            "run this step. Reject the step, or have the owner replace the envelope with a higher ceiling "
            "(`agentic-os authority put-envelope --replace`) and then approve it.")


class ReplayError(Exception):
    """Exact replay could not reproduce the sealed decision path — the recompiled plan's fingerprint or
    the rebuilt ContextEpoch does not match what was sealed at execution time (e.g. templates/registry
    drifted). Fail closed: replay must reproduce the original, or say it cannot. Re-planning against
    changed inputs is the separate, explicit ``re_evaluate`` operation, never a silent fallback here."""


class ReplayRefusedUnverified(ReplayError, LogUnverifiedError):
    """Replay, resume or dispatch was refused because the event log's integrity could not be proven or its check failed."""


def _evidence_refs(evidence: Any) -> list[str]:
    """Extract stable evidence-ref strings from a VerifiedIntent's evidence (or a plain list). Each
    item may be a DecisionEvidence (``field``/``source_ref``), an EvidenceRef (``pin()``), or a dict —
    duck-typed so Mission stays decoupled from runtime_contracts. Empty/opaque items are skipped."""
    refs: list[str] = []
    for e in evidence or ():
        pin = getattr(e, "pin", None)             # EvidenceRef → its content-addressed pin
        if callable(pin):
            refs.append(pin()); continue
        if isinstance(e, dict):
            r = e.get("source_ref") or e.get("ref") or e.get("content_hash") or ""
            fld = e.get("field") or ""
        else:
            r = getattr(e, "source_ref", "") or getattr(e, "content_hash", "") or ""
            fld = getattr(e, "field", "") or ""
        if r:
            refs.append(f"{fld}:{r}" if fld else str(r))
    return refs


def _intent_identity(verified_intent: Any) -> dict[str, Any]:
    """Duck-type a sealed VerifiedIntent into the identity a mission records: its ``content_hash`` and
    the evidence refs it consumed. Accepts a runtime_contracts.VerifiedIntent, a dict, or None; returns
    an empty dict when there is nothing to carry (so a goal-only mission is unchanged)."""
    if verified_intent is None:
        return {}
    if isinstance(verified_intent, dict):
        ch = verified_intent.get("content_hash", "") or ""
        evidence = verified_intent.get("evidence") or verified_intent.get("evidence_refs") or ()
        produced_by = verified_intent.get("produced_by", "") or ""
    else:
        ch = getattr(verified_intent, "content_hash", "") or ""
        evidence = getattr(verified_intent, "evidence", ()) or ()
        produced_by = getattr(verified_intent, "produced_by", "") or ""
    out: dict[str, Any] = {}
    if ch:
        out["intent_content_hash"] = ch
    refs = _evidence_refs(evidence)
    if refs:
        out["evidence_refs"] = refs
    if produced_by:
        out["intent_produced_by"] = produced_by
    return out


class ReplayDivergence(RuntimeError):
    """A restart rebuilt a different program and claimed the original's id.

    `rehydrate` recomputes the graph rather than storing it, which is right —
    the graph is deterministic given the code. The code is the part that
    changes. Nothing compared the recomputed plan against the `signature`
    `PlanCreated` has recorded since the kernel was written, so a deploy
    between the run and the restart produced a mission that folded the
    original's execution events into a program the log never described.

    Raised rather than logged. A caller that genuinely wants the new program
    should plan a new mission, which is what a new program is.
    """


class UnrecoverableAuthority(RuntimeError):
    """A log cannot say what a mission was permitted to do.

    Raised rather than defaulted. The default it replaces was a wildcard, and a
    wildcard is not a conservative guess — it is the most permissive answer
    available, applied precisely where nobody recorded one.
    """


#: keys the runtime owns in a node's resolved inputs; mission inputs can never set them.
_RESERVED_INPUT_KEYS = frozenset({"_goal", "_mission", "_node", "_exec_auth"})
#: keys of the ``_approval`` marker that say who cleared the node, not what the person changed about the action
_MARKER_KEYS = frozenset({"approved", "by", "tenant", "edit", "compensation", "own_approval"})
#: events after a NodeDispatched that record what became of that dispatch
_DISPATCH_OUTCOMES = frozenset({"NodeSucceeded", "NodeFailed", "NodeSkipped", "NodeCompensated"})
_UNRECORDED = object()                  #: a dispatch event that carries no ``grants`` (written before grant snapshots)


#: Probe (read-back) refusals that nothing can cure for a step already dispatched: they are judged by the grants recorded with
#: that dispatch, the recorded ``allowed_capabilities`` and the binding, none of which can change afterwards. A person can only
#: acknowledge the compensation they leave unfinished; a retry would send the undo again and be refused again.
PROBE_FINAL_RULES = frozenset({"grant_denied", "capability_not_allowed", "no_grants", "undo_never_dispatched",
                               "undo_grants_unrecorded", "undo_grants_malformed"})


#: Undo refusals (``_undo_refusal``) that no retry can cure: the read-back rules above, and an undo that is not registered.
UNDO_FINAL_RULES = PROBE_FINAL_RULES | {"undo_unregistered"}


def _declares_effect(spec) -> bool:
    """Whether a registered capability declares that calling it may change something: a side effect, an undo, any
    ``compensation`` declaration (supported, irreversible or preserve), ``irreversible``, ``mission_owned_temporary``, or a
    ``side_effecting`` / ``exclusive`` concurrency mode. Its negation is "registry-declared read-only"."""
    return bool(getattr(spec, "side_effecting", False) or declared_undo(spec)
                or getattr(spec, "compensation", None) is not None
                or getattr(spec, "irreversible", False) or getattr(spec, "mission_owned_temporary", False)
                or getattr(spec, "concurrency_mode", "") in ("side_effecting", "exclusive"))


def _fold_grants(grants: "list[str] | None", e) -> "list[str] | None":
    """One event's effect on a mission's recorded grants (``MissionRuntime._recorded_grants``)."""
    if e.type == "MissionCreated":
        rec = e.payload.get("policy_refs")
        return list(rec) if isinstance(rec, list) else None
    if e.type == "GrantsRestored" and grants is None:
        rec = e.payload.get("policy_refs")
        return list(rec) if isinstance(rec, list) else None
    if e.type == "PolicyChanged" and grants is not None:
        ch = e.payload.get("changes") or {}
        if ch.get("grant"):
            grants = sorted(set(grants) | set(ch["grant"]))
        if ch.get("revoke"):
            grants = [g for g in grants if g not in set(ch["revoke"])]
    return grants


def compensation_summary(events) -> dict:
    """Verified / unverified / failed compensations folded from the log (replay-safe)."""
    return _summ_comp(fold_compensation(events))


class MissionRuntime:
    #: Capability marker: this runtime invokes the ``_pre_exec_ok`` node-admission hook (and ``_meter``)
    #: on every dispatch. An overlay that enforces governance by overriding ``_pre_exec_ok`` checks this
    #: before trusting the seam — so running against a kernel too old to call it fails loudly instead of
    #: silently bypassing the gates. Bump only if the seam contract changes incompatibly.
    SUPPORTS_ADMISSION_SEAM = 1

    def __init__(
        self,
        registry: CapabilityRegistry,
        executor: Executor,
        store: EventStore | None = None,
        planner: Planner | None = None,
        scheduler: TopoScheduler | None = None,
        policy: SchedulePolicy | None = None,
        learning: LearningRouter | None = None,
        verifier=None,
        policy_plane=None,
        learners=None,
        business_values=None,
        disambiguation_confidence: float = 0.75,
        max_concurrency: int = 1,
        secure_executor_for=None,
        authority=None,
        authority_key=None,
        approval_grant_ttl_s: float | None = None,
        resume_grant_ttl_s: float = 900.0,
        approval_ttl_s: float | None = None,        # deprecated alias of approval_grant_ttl_s (the name collided with the request TTL)
        service_resume: "ServiceResume | None" = None,   # unattended resume: explicit, default None = refuse (owner decision 2026-11-06)
        test_policy: "AuthorityTestPolicy | None" = None,  # non-production only: the explicit, named stand-in for an owner's envelope
        principal_verifier=None,                          # checks the proof on an AuthenticatedPrincipal; default = this process's authentication layer
        evidence_verifier=None,  # gateway business_keys.EvidenceVerifier contract, trusted boot wiring only
        probe_refs=None, readback_required=(),  # trusted capability names, independent of adapter availability
    ):
        from .profile import ProfileError, assert_authority, is_production  # noqa: PLC0415
        from .grants import refuse_wildcard_opt_in_where_forbidden  # noqa: PLC0415
        refuse_wildcard_opt_in_where_forbidden()          # a startup error, never a silent downgrade, in production or a packaged build
        if test_policy is not None:
            if is_production():
                raise ProfileError("an AuthorityTestPolicy is never honoured in the production profile: "
                                   "the owner's envelope is the only authority there")
            self.test_policy = test_policy
        if authority is not None:
            self.authority = authority
        if authority_key is not None:
            self.authority_key = authority_key
        self._evidence_verifier = evidence_verifier
        self.probe_refs = probe_refs
        self._readback_required = frozenset((readback_required,) if isinstance(readback_required, str) else readback_required)
        assert_authority(self.authority, where="MissionRuntime")      # production: no durable guard, no start
        self.registry = registry
        self.executor = executor
        # Opt-in per-mission secured executor. When wired (by the enterprise boot path), `secure_executor_for(m)`
        # returns a mission-scoped Executor carrying that mission's leased AuthorityContext + a boundary
        # SecurityMonitor + the credential broker. Built lazily per mission and cached by id (so `_saga`,
        # which runs outside `run()`, reuses the same one). None → the shared open executor, unchanged.
        self._secure_executor_for = secure_executor_for
        self._executors: dict[str, Executor] = {}
        # Execution concurrency: how many ready-wave nodes run at once. Default 1 = the historical serial
        # drain (byte-identical behaviour); >1 dispatches independent ready nodes concurrently (bounded,
        # per-operator limits honoured). Env AGENTIC_OS_MISSION_CONCURRENCY overrides. The plan fingerprint,
        # node identity, idempotency and event-sourced replay are unaffected — only wall-clock changes.
        import os as _os
        self.max_concurrency = max(1, int(_os.getenv("AGENTIC_OS_MISSION_CONCURRENCY") or max_concurrency))
        # below this fused-belief confidence (or on conflict) an input is disambiguated, not trusted
        self.disambiguation_confidence = disambiguation_confidence
        self.store = EventStore() if store is None else store        # `or` would swap an empty-looking store for a blank one
        if not callable(getattr(self.store, "check_integrity", None)):
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "%s has no check_integrity: this runtime can record and read missions but will REFUSE to replay, resume or "
                "dispatch them. %s", type(self.store).__name__, getattr(self.store, "INTEGRITY_UNAVAILABLE", ""))
        self.planner = planner or TemplatePlanner()
        self.scheduler = scheduler or TopoScheduler()
        self.policy = policy or SchedulePolicy()
        self.learning = learning or LearningRouter(registry)
        # The EFFECTIVE per-wave concurrency is bounded by BOTH the executor pool (max_concurrency) and how
        # many the scheduler releases at once (policy.max_concurrency). Surfacing the min makes the two
        # ceilings observable so they can never silently diverge (e.g. pool 8 throttled to 4 by policy).
        self.repo = MissionRepository(self.store)
        # P7: the evidence + verification plane — a result must pass acceptance before it becomes
        # authoritative world state (the observed → verified → committed gate).
        self.evidence = EvidenceLog(self.store)
        self.verifier = verifier or CompositeVerifier(registry, lambda m: set(m.policy_refs))
        # P8: the policy & human-decision plane — approval is a decision (mandatory OR mission-policy
        # OR dynamic risk), not a static flag; it emits an evidence-backed packet for the approver.
        self.policy_plane = policy_plane or PolicyDecisionPlane(
            registry, learning=self.learning, granted_of=lambda m: set(m.policy_refs),
            evidence=self.evidence)
        # The Context Runtime — the single door for every context decision (policy, belief, model). The
        # runtime states a need; the Context Runtime resolves it. Production swaps this for the real CR.
        self.context = LocalContextRuntime(registry, self.policy_plane)
        self.lifecycle = LifecycleRegistry()   # mission lifecycle hooks (no-op until a contributor is installed)
        # P9b: three separate learners behind a promotion gate. They only RECOMMEND — nothing
        # mutates production routing until a policy promotes it (Observe→Recommend→Shadow→Promote).
        self.learners = learners or LearningStack()
        self.business_values = dict(business_values or {})   # per-kind USD overrides (see business_value_for)
        # P10: governance read-model over the auditable event log (policy versions + interventions).
        self.governance = GovernanceLog(self.store)
        self._plans: dict[str, ExecutionPlan] = {}     # plan_id/mission_id -> plan (recompilable)
        self._missions: dict[str, Mission] = {}
        self._run_locks: dict[str, threading.RLock] = {}
        self.quarantined: dict[str, str] = {}      # in-flight missions that could not be restored on start
        self.unverified: dict[str, str] = {}       # the subset held back because the log's integrity could not be proven
        self._run_locks_guard = threading.Lock()
        #: Node ids whose approval predates capability scoping. Surfaced by
        #: `approval_scope` so replay evidence does not imply an old event
        #: recorded information it never held.
        self._legacy_approvals: set[str] = set()
        # Replay boundary. A mission whose in-memory state came from `rehydrate` is RECONSTRUCTED: reading it is free, but
        # executing it (run / approve / resume / saga / any tool call) needs a current grant obtained through
        # `grant_resume` (permission plane check), and only approvals bound to the CURRENT plan/evidence/intent and
        # unexpired are honoured - a historical approval receipt is evidence, never authority.
        self.approval_grant_ttl_s = float(86400.0 if approval_grant_ttl_s is None and approval_ttl_s is None
                                          else (approval_grant_ttl_s if approval_grant_ttl_s is not None else approval_ttl_s))
        import math
        if not math.isfinite(self.approval_grant_ttl_s) or self.approval_grant_ttl_s <= 0:
            raise ValueError("approval_grant_ttl_s must be finite and positive")
        self.approval_ttl_s = self.approval_grant_ttl_s     # deprecated alias (read-only by convention)
        self.resume_grant_ttl_s = float(resume_grant_ttl_s)
        self.service_resume = service_resume
        self._principal_verifier = principal_verifier
        self._reconstructed: set[str] = set()
        self._resume_grants: dict[str, dict] = {}
        self._not_honoured: set[tuple] = set()

    @property
    def forks(self):
        """Fork/join controller (docs/MISSION_EXECUTION.md): parallel branches inside a Mission."""
        fc = getattr(self, "_forks", None)
        if fc is None:
            from .fork_join import ForkJoinController  # noqa: PLC0415 - lazy: forks are opt-in
            fc = self._forks = ForkJoinController(self)
        return fc

    # ── log integrity (mandatory) ─────────────────────────────────────────────
    def _require_log_integrity(self, mission_id: str, action: str) -> None:
        """Refuse ``action`` unless the store PROVES the log's integrity right now (``integrity.require_integrity``). Called before
        anything is written or sent: at replay, at every resume path, and again immediately before each dispatch."""
        require_integrity(self.store, mission_id, action, error=ReplayRefusedUnverified)

    # ── world state ──────────────────────────────────────────────────────────
    def _world(self, mission_id: str) -> WorldState:
        return WorldState(mission_id, self.store, belief.fuse)

    # ── create + plan + simulate ──────────────────────────────────────────────
    def create_mission(self, goal: str, *, constraints: list[str] | None = None,
                        policy_refs: list[str] | None = None, budget: Budget | None = None,
                        template: str | None = None, verified_intent: Any = None,
                        policy: "MissionPolicy | None" = None,
                        principal: Any = None, tenant: str = "",
                        inputs: dict | None = None, intervention_id: str = "",
                        selected_capability: str = "", bind_selected: bool = False,
                        failure_policy: str = "", allowed_capabilities: "list[str] | None" = None,
                        gateway_origin: dict | None = None) -> Mission:
        # v0.2.x Slice 1 — carry the Discovery seal across the boundary. ``verified_intent`` is an
        # optional sealed VerifiedIntent (duck-typed: a runtime_contracts.VerifiedIntent, or a dict, or
        # anything exposing ``content_hash``/``evidence``); its identity is recorded on the mission and
        # in MissionCreated so the exact evidence a decision used is resolvable at replay/EXPLAIN time.
        # mission-policy/v1 — an optional named MissionPolicy is the mission's single pinned authority.
        identity = _intent_identity(verified_intent)
        # Every grant a mission can hold is admitted here, whatever argument carried it (``policy_refs``, a MissionPolicy's
        # ``grants``); nothing else on this call (``inputs``, ``verified_intent``, ``template``) can add one. Raises
        # InvalidGrants before anything is recorded. Done in the method body, so no caller wrapper is needed or relied on.
        policy_refs = self._admitted_grants(policy_refs, policy)
        allowed = self._validated_capabilities(allowed_capabilities)
        m = Mission(goal=goal, constraints=constraints or [], policy_refs=policy_refs, allowed_capabilities=allowed,
                    policy=policy, budget=budget or Budget(), template=template,
                    world_state_id=new_id("world"),
                    principal=principal, tenant=tenant,
                    # a decision must not be able to smuggle an approval marker through its inputs
                    inputs=strip_approval_keys(dict(inputs or {})),
                    intervention_id=intervention_id or "",
                    failure_policy=(failure_policy or "").upper(),
                    selected_capability=selected_capability or "",
                    bind_selected=bool(bind_selected and selected_capability),
                    intent_content_hash=identity.get("intent_content_hash", ""),
                    evidence_refs=identity.get("evidence_refs", []))
        from .compensation_policy import resolve_default_detailed  # noqa: PLC0415
        _dp, m.default_policy_source, m.default_policy_warning = resolve_default_detailed(template)
        m.default_failure_policy = _dp.value                            # frozen: replay never reads the env
        self._missions[m.id] = m
        # `policy_refs` is part of the record, not only of the object. Without
        # it the log says what happened and cannot say why it was allowed, and
        # `rehydrate` had no choice but to invent an authority on restart.
        from .principal import default_issuer
        authenticated = (principal is not None and default_issuer().verify(principal)
                         and principal.tenant == tenant)
        self.store.append("MissionCreated", m.id,
                          {**({"authenticated_actor": principal.id} if authenticated else {}),
                           "goal": goal, "template": template, "constraints": m.constraints,
                           "policy_refs": list(m.policy_refs or []),
                           **({"allowed_capabilities": list(m.allowed_capabilities)} if m.allowed_capabilities else {}),
                           # Carry the delegating identity + which argument keys were supplied (keys, not
                           # values, so sensitive inputs don't land in the ledger) so a delegated mission
                           # records who asked and what it was handed, instead of only a goal string.
                           "principal": getattr(m.principal, "id", m.principal) if m.principal else None,
                           "tenant": m.tenant or None,
                           **({"gateway_origin": dict(gateway_origin)} if gateway_origin else {}),
                           "budget": {"usd": m.budget.usd, "tokens": m.budget.tokens,
                                      "human_minutes": m.budget.human_minutes,
                                      "wall_clock_s": m.budget.wall_clock_s},
                           # the Decision↔Mission link, mission side (the InterventionRecord holds the other)
                           "intervention_id": m.intervention_id or None,
                           "input_keys": sorted(m.inputs.keys()) if m.inputs else [],
                           # Event-sourced delivery: only a mission that names its selected capability records
                           # the (approval-stripped) input VALUES, because replay must re-deliver them.
                           **self._selected_record(m),
                           **({"failure_policy": m.failure_policy} if m.failure_policy else {}),
                           "default_failure_policy": m.default_failure_policy,
                           "default_policy_source": m.default_policy_source,
                           **({"default_policy_warning": m.default_policy_warning} if m.default_policy_warning else {}),
                           # mission-policy/v1 — pin the named policy identity onto mission creation
                           "policy": (m.policy.ref if m.policy else None),
                           "policy_body": (m.policy.to_dict() if m.policy else None),
                           "policy_digest": (m.policy.digest() if m.policy else None),
                           **identity,
                           # last, so no spread record above can replace the admitted grants
                           "policy_refs": list(m.policy_refs or [])})
        self.lifecycle.dispatch(MissionStarted(mission_id=m.id, goal=goal, template=template))
        try:
            self._plan_and_gate(m)
        except CompileError as e:
            # stage-1 scoping left no permitted way to achieve an outcome — fail closed, don't crash
            self._set_state(m, MissionState.FAILED)
            import logging  # noqa: PLC0415
            logging.getLogger(__name__).warning("mission %s blocked, no permitted plan: %s", m.id, e)
            self.store.append("MissionBlocked", m.id, {"reason": "no_permitted_plan", "detail": str(e)})
        return m

    @staticmethod
    def _inputs_digest(inputs: dict) -> str:
        """sha256 of the canonical JSON of the approval-stripped inputs (values never leave memory)."""
        import hashlib
        from .approval import canonical
        return hashlib.sha256(canonical(strip_approval_keys(dict(inputs or {})))).hexdigest()

    @staticmethod
    def _review_digest(inputs):
        from .approval import canonical
        return _hashlib.sha256(canonical({k: v for k, v in inputs.items() if k not in ("_approval", "_node")})).hexdigest()

    @staticmethod
    def _edit_digest(edit):
        from .approval import canonical
        return _hashlib.sha256(canonical({"edit": edit})).hexdigest()

    @staticmethod
    def _approval_scope(m, node, attempt):
        """Identify the exact destination and dispatch the approver was shown."""
        from .approval import canonical
        return _hashlib.sha256(canonical({
            "mission": str(m.id), "tenant": m.tenant, "node": node.id, "capability": node.capability,
            "operator": node.operator, "resource": getattr(node, "resource", ""), "attempt": attempt,
        })).hexdigest()

    def _next_dispatch(self, m, node):
        # A durable dispatch consumes approval even if its acknowledgement was lost.
        return 1 + sum(e.type == "NodeDispatched" and e.payload.get("node_id") == node.id
                       for e in self.store.for_mission(m.id))

    def _approval_changed(self, m, node, inputs):
        grant = next((e.payload for e in reversed(self.store.for_mission(m.id))
                      if e.type == "ApprovalGranted" and e.payload.get("node_id") == node.id), None)
        if grant is None:
            return True
        if grant.get("approval_scope") != self._approval_scope(m, node, self._next_dispatch(m, node)):
            return True
        if grant.get("edit_sha256") != self._edit_digest(grant.get("edit")):
            return True
        if inputs.get("_approval") != self._approval_marker(m.id, node.id) or inputs.get("_node") != node.id:
            return True
        if not float(grant.get("expires_at") or 0) > _wall():
            return True
        return grant.get("inputs_sha256") != self._review_digest(inputs)

    def _check_approval_dispatch(self, m, node, inputs, approved):
        if not approved and "_approval" not in inputs:
            return True
        if approved and not self._approval_changed(m, node, inputs):
            return True
        self.store.append("ApprovalInvalidated", m.id, {"node_id": node.id, "capability": node.capability,
                                                        "reason": "approval changed before dispatch"})
        self._park(m, node)
        return False

    def _node_inputs_digest(self, m: Mission, world: WorldState, node) -> str:
        """sha256 of the inputs this node WOULD be dispatched with now (approval markers excluded), so what a
        human approved can be compared with what is about to run."""
        resolved = self._resolve_inputs(m, world, node)
        return self._review_digest(resolved)

    def _action_summary(self, m: Mission, world: WorldState, node) -> dict:
        """The concrete facts shown to the approver (see ``approval.action_summary_of``)."""
        from .approval import action_summary_of  # noqa: PLC0415
        return action_summary_of(self._resolve_inputs(m, world, node))

    def _selected_record(self, m: Mission) -> dict:
        """What ``MissionCreated`` records about a launcher-selected capability and its inputs.

        PRIVACY: the ledger is append-only and hash-chained, and decision inputs may hold customer data
        (an erasure request carries the subject's email). By default only the input KEYS and a SHA-256
        digest are recorded, never values; rehydrate must be re-supplied the values and verifies them
        against the digest. Setting ``AGENTIC_OS_RECORD_MISSION_INPUT_VALUES=1`` records the values in the
        immutable ledger so replay is self-contained; that is a deliberate privacy trade-off (the values
        cannot be erased later and are visible to anything that projects the ledger), so enable it only
        where inputs are non-personal or the deployment accepts that."""
        if not m.selected_capability:
            return {}
        rec = {"selected_capability": m.selected_capability, "bind_selected": m.bind_selected,
               "inputs_sha256": self._inputs_digest(m.inputs)}
        if os.environ.get("AGENTIC_OS_RECORD_MISSION_INPUT_VALUES", "").strip().lower() in ("1", "true", "yes"):
            rec["inputs"] = to_jsonable(m.inputs)
        return rec

    def cancel_mission(self, mission_id: str, reason: str = "") -> Mission:
        """Cancel a mission that has not executed anything (e.g. a launch the launcher refused after
        inspecting the compiled plan). Records ``MissionCancelled`` so the refusal is on the ledger."""
        m = self._missions[mission_id]
        if m.state is MissionState.COMPENSATION_FAILED or (m.outcome or {}).get("compensation_incomplete"):
            from .compensation_runner import InterventionError  # noqa: PLC0415
            raise InterventionError("mission has a forward effect awaiting compensation (parked/failed): cancel "
                                    "would hide it; use the compensation routes (acknowledge / verify_manually)")
        self._set_state(m, MissionState.CANCELLED)
        self.store.append("MissionCancelled", m.id, {"reason": reason})
        plan = self._plans.get(mission_id)
        status = self.repo.node_status(mission_id) if plan is not None else {}
        if plan is not None and any(status.get(n.id) == NodeState.DONE and n.side_effecting
                                    for n in plan.graph.nodes):
            # a cancelled mission may have left effects (e.g. a held lock): record them, never lose them
            from .compensation_runner import settle  # noqa: PLC0415
            settle(self, m, plan)
        return m

    def create_mission_from_intent(self, intent, *, policy_refs: list[str] | None = None,
                                   budget: Budget | None = None) -> Mission:
        """The Discovery-fed entry point: a mission from a sealed `VerifiedIntent`.

        The difference from `create_mission` is not the argument type. It is
        that nothing below this call can read the user's sentence, because the
        artifact does not contain it — `VerifiedIntent` carries `utterance_ref`
        and never the utterance. The invariant stops being a rule anyone has to
        remember and becomes a property of what was passed in.

        `goal` is still set, because `Mission` requires one and operators log
        it. It is a label derived from the objective, and it is not consulted:
        `IntentPlanner` accepts the parameter and ignores it, and a test
        corrupts it to prove that.
        """
        from .from_intent import IntentPlanner, check_executable, mission_record, template_for

        # Refuse before anything is recorded. A mission created and then blocked
        # leaves a log entry for a request that was never admissible, and the
        # next reader has to work out which blocked missions were real.
        check_executable(intent)
        template = template_for(intent)
        policy_refs = self._validated_grants(policy_refs)     # raises InvalidGrants before anything is recorded

        m = Mission(goal=f"objective:{intent.objective}", constraints=[],
                    policy_refs=policy_refs, budget=budget or Budget(),
                    template=template, world_state_id=new_id("world"))
        self._missions[m.id] = m
        self.store.append("MissionCreated", m.id,
                          {"goal": m.goal, "template": template,
                           "constraints": m.constraints,
                           **mission_record(intent),
                           # last, so the intent record cannot replace the admitted grants
                           "policy_refs": list(m.policy_refs or [])})
        self.lifecycle.dispatch(MissionStarted(mission_id=m.id, goal=m.goal,
                                               template=template))
        try:
            self._plan_and_gate(m, planner=IntentPlanner(),
                                context={"verified_intent": intent})
        except CompileError as e:
            self._set_state(m, MissionState.FAILED)
            import logging  # noqa: PLC0415
            logging.getLogger(__name__).warning("mission %s blocked, no permitted plan: %s", m.id, e)
            self.store.append("MissionBlocked", m.id,
                              {"reason": "no_permitted_plan", "detail": str(e)})
        return m

    def _scoped(self, m: Mission) -> PolicyScopedRegistry:
        """Stage-1 policy scoping: the planner/compiler/simulator only ever see the capabilities
        this mission's principal is permitted to use."""
        return PolicyScopedRegistry(self.registry, m.policy_refs, self._mission_only(m))

    def _bound_capabilities(self, m: Mission, events: "list | None" = None) -> "set[str] | None":
        """For a mission created with ``bind_selected``: the bound capability and its declared undo, the only capabilities it, or
        a fork of it, may use. Read from ``MissionCreated`` and from the live mission; if they disagree, nothing. None when unbound.
        ``events``: the mission's events when the caller has already read them (one read per check)."""
        names = set()
        if getattr(m, "bind_selected", False) and getattr(m, "selected_capability", ""):
            names.add(m.selected_capability)
        created = next((e for e in (self.store.for_mission(m.id) if events is None else events) if e.type == "MissionCreated"), None)
        if created is not None and created.payload.get("bind_selected") and created.payload.get("selected_capability"):
            names.add(created.payload["selected_capability"])
        if not names:
            return None
        if len(names) > 1:
            return set()
        cap = next(iter(names))
        undo = self._registered_undo(cap)
        return {cap, undo} if undo else {cap}

    def _mission_only(self, m: Mission) -> "list[str] | None":
        """The capabilities a mission may use beyond what its grants cover: ``allowed_capabilities`` intersected with the binding of a
        bound mission. None when neither applies."""
        allowed = list(getattr(m, "allowed_capabilities", None) or []) or None
        bound = self._bound_capabilities(m)
        if bound is None:
            return allowed
        return sorted(bound if allowed is None else bound & set(allowed))

    def _plan_and_gate(self, m: Mission, revision: int = 1, reason: str = "initial",
                       planner=None, context: dict | None = None) -> None:
        scoped = self._scoped(m)
        if planner is None and m.bind_selected:
            from .planner import ExplicitCapabilityPlanner
            planner, context = ExplicitCapabilityPlanner(scoped), {"capability": m.selected_capability,
                                                                  **(context or {})}
        planner = planner or self.planner
        intent = planner.plan(m.id, m.goal, {"template": m.template, **(context or {})})
        # P9a: active plan selection — generate bounded candidates, policy-prune, simulate, score,
        # select. The default (rank-best) plan is kept unless a candidate clearly wins.
        selector = ActivePlanner(scoped, self.policy, self.learning)
        plan, candidates = selector.select(m, intent, revision=revision, reason=reason)
        plan, promoted_choice = self._apply_promoted_choice(m, plan, candidates)
        plan.projection = plan.projection or simulate(plan, m, scoped, self.policy)
        self._plans[m.id] = plan
        m.active_plan_id = plan.id
        # v0.2.x Slice 2 — bind the ContextEpoch (the evidence view this plan was made against) and the
        # plan fingerprint (its structural identity), and persist both so a restart can EXACT-REPLAY:
        # reproduce this same plan against this same pinned evidence, or explicitly re-evaluate instead.
        sig = self._signature(plan)
        epoch = epoch_from_refs(m.evidence_refs, pins=[m.intent_content_hash] if m.intent_content_hash else [])
        m.context_epoch_id = epoch.id
        # Fingerprint the deterministic structural identity (the capability signature); intent_id is
        # provenance and may be freshly minted per compile, so it is deliberately excluded.
        fp = plan_fingerprint(sig, security=self._security_envelope(m))
        self.store.append("PlanCreated", m.id,
                          {"plan_id": plan.id, "revision": revision, "reason": reason,
                           "signature": sig, "projection": plan.projection,
                           # The template the planner *resolved*, not the one the caller asked for —
                           # so a restart doesn't re-derive it (TemplatePlanner would keyword-match the
                           # goal prose again).
                           "template": getattr(intent, "template", None) or m.template,
                           "plan_fingerprint": fp, "context_epoch_id": epoch.id,
                           "context_epoch_refs": list(epoch.derived_from),
                           "context_epoch_pins": list(epoch.pins)})
        if len(candidates) > 1:
            self.store.append("PlanSelected", m.id,
                              {"plan_id": plan.id, "considered": len(candidates),
                               "candidates": [{"label": c.label, "score": round(c.score, 3),
                                               "expected_usd": c.projection.expected_usd,
                                               "expected_success": c.projection.expected_success,
                                               "within_budget": c.projection.within_budget,
                                               "selected": c.selected} for c in candidates],
                               "promoted_choice": promoted_choice})
        self.store.append("PlanActivated", m.id, {"plan_id": plan.id})
        comp_errors = validate_plan_compensation(plan.graph.nodes, self.registry.get,
                                                 strict=strict_undo_targets())
        undo_withheld = self._undo_not_permitted(m, plan.graph.nodes)
        if comp_errors:    # a node declares an undo the registry does not: refuse the plan, run nothing
            self._set_state(m, MissionState.FAILED)
            self.store.append("MissionBlocked", m.id, {"reason": "compensation_undeclared", "notes": comp_errors})
        elif undo_withheld:
            # an undo runs side effects: one the mission may not use refuses the plan before its forward step can run
            import logging  # noqa: PLC0415
            logging.getLogger(__name__).warning("mission %s blocked: %s", m.id, "; ".join(undo_withheld))
            self._set_state(m, MissionState.FAILED)
            self.store.append("MissionBlocked", m.id, {"reason": "compensation_not_granted", "notes": undo_withheld})
        elif not plan.projection.within_budget:
            self._set_state(m, MissionState.FAILED)
            self.store.append("MissionBlocked", m.id,
                              {"reason": "over_budget", "notes": plan.projection.notes})
        else:
            self._set_state(m, MissionState.PLANNING)

    def _apply_promoted_choice(self, m: Mission, plan: ExecutionPlan, candidates) -> tuple:
        """The ONE reader of ``LearningStack.promoted_choice`` on the planning path. The learners only
        RECOMMEND (shadow); once governance has PROMOTED a plan-policy choice (mission kind -> plan
        signature) or a routing choice (outcome -> capability), the already policy-pruned, simulated and
        within-budget candidate that embodies it is preferred over the rank-best default. Anything not
        promoted, not among the admissible candidates, or over budget changes nothing (shadow-only).
        Returns (plan, description-or-None)."""
        kind = m.template or "mission"
        wanted_sig = self.learners.promoted_choice("plan_policy", kind)
        pick, why = None, None
        for c in candidates:
            if c.plan is plan or not c.projection.within_budget:
                continue
            if wanted_sig and self._signature(c.plan) == wanted_sig:
                pick, why = c, f"plan_policy/{kind}={wanted_sig}"
                break
            if len(c.prefer) == 1:
                outcome, cap = next(iter(c.prefer.items()))
                if self.learners.promoted_choice("routing", outcome) == cap:
                    pick, why = c, f"routing/{outcome}={cap}"
                    break
        if pick is None:
            return plan, None
        for c in candidates:
            c.selected = c is pick
        pick.plan.projection = pick.projection
        return pick.plan, why

    # ── run loop (resumable) ──────────────────────────────────────────────────
    def _executor_for(self, m: Mission) -> Executor:
        """The executor a mission runs on: its cached per-mission secured executor when the security planes
        are wired, else the shared open executor. Cached by mission id so `run()` and `_saga()` agree.

        This is also the single choke point every tool invocation passes through (run, concurrent waves, sagas), so the
        replay authorization is enforced here as well as at the public entry points."""
        self._require_execution_authority(m.id)
        if self._secure_executor_for is None:
            ex = self.executor
        else:
            ex = self._executors.get(m.id)
            if ex is None:
                ex = self._secure_executor_for(m) or self.executor
                self._executors[m.id] = ex
        if hasattr(ex, "evidence_probe"):
            cur = ex.evidence_probe
            if cur is None:
                ex.evidence_probe = self._compensation_evidence   # durable, restart-safe evidence
                ex.undo_registry = self._registered_undo
                ex.compensation_requires_approval = self._compensation_requires_approval
            elif getattr(cur, "__self__", None) is not self:
                raise RuntimeError("executor is already bound to another runtime's event log for "
                                   "compensation evidence; use one executor per runtime")
        return ex

    def _undo_not_permitted(self, m: Mission, nodes) -> "list[str]":
        """The plan's declared undos (of a registered capability) that the mission's grants or ``allowed_capabilities`` do not
        permit, as notes. The scoped registry is the one the planner sees, so the same rule decides the forward step and its undo."""
        scoped, out = self._scoped(m), []
        for n in nodes:
            undo = getattr(n, "undo", None)
            if undo and undo != n.capability and self.registry.get(undo) is not None and scoped.get(undo) is None:
                out.append(f"{n.id}: the undo '{undo}' of '{n.capability}' is not permitted by this mission's grants "
                           "or allowed_capabilities")
        return out

    def _undo_refusal(self, m: Mission, node):
        """The execution-boundary check for an undo about to be dispatched, on every compensation trigger (failure, reject,
        retroactive revoke, retry, approval; forks; the AOS-DD uncommitted-effect path). None when it may run, else the DENY
        Decision, also recorded as ``ExecutionAuthorityRefused`` (phase ``compensate``); the caller records the denial, which a
        person then sees as a compensation intervention.

        The undo is judged by the grants recorded with its forward step's dispatch (``NodeDispatched`` / ``BranchStarted``
        ``grants``), not the grants in force now: a revoke, retroactive or not, must not strand the effect it is revoking. The
        snapshot is the grants the forward step itself ran under (recorded AND live, ``_grants_in_force``), so it widens nothing
        provided the log is trusted; a snapshot naming a grant the log did not record at that point is refused. Everything else is read now:
        the undo must be the forward capability's own registered undo, and it is held to ``allowed_capabilities``, the binding and
        any MissionPolicy grants exactly as a forward step is (``_grant_refusal``). A step with no dispatch on record, or whose
        dispatch records no readable grants (a log written before this rule), gets no undo authority."""
        from types import SimpleNamespace  # noqa: PLC0415
        from .authority import Decision, Verdict  # noqa: PLC0415
        undo = SimpleNamespace(id=f"{node.id}:undo", capability=node.undo, produces="")
        declared = self._registered_undo(node.capability)
        snap, why = self._grants_at_dispatch(m.id, node.id)
        if not node.undo or self.registry.get(node.undo) is None:
            res = Decision(Verdict.DENY, "undo_unregistered",
                           f"the undo {node.undo!r} of {node.capability!r} is not a registered capability: it is never invoked")
        elif declared != node.undo:
            res = Decision(Verdict.DENY, "undo_not_declared",
                           f"{node.undo!r} is not the registered undo of {node.capability!r} ({declared!r})")
        elif snap is None:
            res = Decision(Verdict.DENY, why, {
                "undo_never_dispatched": f"step {node.id!r} has no dispatch on record: no undo authority",
                "undo_grants_unrecorded": f"the dispatch of step {node.id!r} records no grants (a log written before grant "
                                          "snapshots): its undo has no recorded authority; a person must decide",
                "undo_grants_malformed": f"the grants recorded with the dispatch of step {node.id!r} cannot be read, or name a "
                                         "grant the log did not record at that point: no undo authority"}[why])
        else:
            res = self._grant_refusal(m, undo, grants_at_dispatch=snap)
        if res is not None:
            self._record_refusal(m, undo, res, False, phase="compensate")
        return res

    def _grants_at_dispatch(self, mission_id: str, node_id: str) -> "tuple[list[str] | None, str]":
        """The grants recorded with the dispatch of ``node_id`` that produced its outcome: the last ``NodeDispatched`` or
        ``BranchStarted`` for it before its first success (else the last one): a later dispatch of the same node is not the
        call whose effect is being undone. ``(grants, "")``, or ``(None, reason)`` with reason ``undo_never_dispatched``,
        ``undo_grants_unrecorded`` or ``undo_grants_malformed``. Malformed includes a snapshot naming a grant the log did not
        record at that point (defence in depth against a dispatch event written by something other than the runtime). A grant
        named twice is read once: earlier kernels could record one twice, and a repeat widens nothing."""
        snap: "object" = None
        at: "list[str] | None" = None             # the grants the log recorded when that dispatch was written
        seen = frozen = False
        recorded: "list[str] | None" = None
        for e in self.store.for_mission(mission_id):
            recorded = _fold_grants(recorded, e)
            if e.payload.get("node_id") != node_id:
                continue
            if e.type in ("NodeDispatched", "BranchStarted") and not frozen:
                seen = True
                snap, at = e.payload.get("grants", _UNRECORDED), (list(recorded) if recorded is not None else None)
            elif e.type in ("NodeSucceeded", "BranchSucceeded") and seen:
                frozen = True
        if not seen:
            return None, "undo_never_dispatched"
        if snap is _UNRECORDED:
            return None, "undo_grants_unrecorded"
        if not isinstance(snap, list) or not all(isinstance(g, str) and g for g in snap):
            return None, "undo_grants_malformed"      # not a list of non-empty names
        snap = list(dict.fromkeys(snap))             # read as its set: 0.8.3 could copy a duplicate recorded grant; it widens nothing
        if at is None or not set(snap) <= set(at):
            return None, "undo_grants_malformed"
        return list(snap), ""

    def _sends_as_execution(self, node) -> bool:
        """Whether a dispatched step with no recorded outcome must be treated as a possible effect (outcome unknown) rather than
        simply run again. True for a side effect, and also for a step registered ``side_effecting=False`` that still declares an
        undo, any ``compensation`` (supported, irreversible or preserve), ``irreversible``, ``mission_owned_temporary``, or a
        ``side_effecting`` / ``exclusive`` concurrency mode: each says the call changes something.
        Also true for a capability that is not registered (nothing says it is safe to repeat)."""
        if getattr(node, "side_effecting", False):
            return True
        spec = self.registry.get(node.capability) if callable(getattr(self.registry, "get", None)) else None
        return spec is None or _declares_effect(spec)

    def _probe_refusal(self, m: Mission, node, probe: str, phase: str):
        """The check before a compensation read-back (``compensation.verify``, phase ``verify``; ``compensation.preconditions``,
        phase ``preconditions``) of forward step ``node`` is invoked. None when it may run, else the DENY Decision, already
        recorded as ``ExecutionAuthorityRefused`` with that phase. It may run only if the probe is registered and declared
        read-only (no side effect, undo, compensation, irreversible or temporary declaration, no writing concurrency mode), and
        the grants recorded with the forward step's dispatch, ``allowed_capabilities`` and the binding cover it, exactly as
        for that step's undo (``_undo_refusal``). A read-back that a person would have to approve, or that the mission's policy
        denies, is refused too (``_probe_gate``): it runs without a person. A refusal is never read as verified or as a
        precondition that holds; one in ``PROBE_FINAL_RULES`` cannot be cured for this step, and the runner marks it final."""
        from types import SimpleNamespace  # noqa: PLC0415
        from .authority import Decision, Verdict  # noqa: PLC0415
        target = SimpleNamespace(id=f"{node.id}:undo:{phase}", capability=probe, produces="")
        spec = self.registry.get(probe) if callable(getattr(self.registry, "get", None)) else None
        snap, why = self._grants_at_dispatch(m.id, node.id)
        if spec is None:
            res = Decision(Verdict.DENY, "probe_unregistered", f"'{probe}' is not a registered read-only capability")
        elif _declares_effect(spec):
            res = Decision(Verdict.DENY, "probe_not_read_only",
                           f"'{probe}' is not a registered read-only capability: it declares an effect")
        elif (gate := self._probe_gate(m, spec, target.id)) is not None:
            res = Decision(Verdict.DENY, *gate)
        elif snap is None:
            res = Decision(Verdict.DENY, why, f"the {phase} read-back of step {node.id!r} has no recorded authority ({why})")
        else:
            owner_bound = node.capability in (self._bound_capabilities(m) or set())    # the bound step's own read-back
            res = self._grant_refusal(m, target, grants_at_dispatch=snap,
                                      also_bound=frozenset({probe}) if owner_bound else frozenset())
        if res is not None:
            self._record_refusal(m, target, res, False, phase=phase)
        return res

    def _probe_gate(self, m: Mission, spec, target_id: str) -> "tuple[str, str] | None":
        """A read-back is invoked without a person, so one the forward gate would put before a person, or that the mission's
        policy denies, is refused rather than run unapproved. The decision is the forward gate's own
        (``policy_plane.decide`` on the read-back as a read-only step), so the two cannot drift: the registered
        ``approval_required`` flag, the mission's ``approval:`` constraints and its ``MissionPolicy``, ORed exactly as for a
        forward step. ``probe_denied_by_policy`` when the policy denies it; ``probe_requires_approval`` when a mandatory or
        mission-policy rule gates it. A gate from the dynamic risk score alone does not refuse a read-back (it is read-only and
        scoped to the step's own grants; see docs/MISSION_EXECUTION.md). None when nothing gates it."""
        from .types import ApprovalRule, Node  # noqa: PLC0415
        probe = Node(id=target_id, capability=spec.name, operator=getattr(spec, "operator", "") or "",
                     approval_required=bool(getattr(spec, "approval_required", False)), side_effecting=False)
        plan = self._plans.get(m.id)
        dec = self.policy_plane.decide(probe, self._world(m.id), m, plan.graph if plan is not None else None)
        if getattr(dec, "denied", False):
            return "probe_denied_by_policy", (f"the mission's policy denies the read-back '{spec.name}'"
                                              + (f" ({dec.policy_ref})" if getattr(dec, "policy_ref", "") else ""))
        gating = [r for r in (dec.rules or []) if r in (ApprovalRule.MANDATORY.value, ApprovalRule.MISSION_POLICY.value)]
        if dec.required and gating:
            return ("probe_requires_approval", f"the read-back '{spec.name}' needs an approval ({', '.join(gating)}); a read-back "
                                               "runs without a person, so it is not invoked")
        return None

    def _registered_undo(self, capability: str) -> "str | None":
        spec = self.registry.get(capability)
        undo = declared_undo(spec) if spec is not None else None
        # an undo that names a capability nobody registered is NOT a registered undo: it never receives the
        # evidence-bound compensation marker (CompensationUndeclaredTarget warns; see docs/COMPENSATION.md)
        return undo if undo and self.registry.get(undo) is not None else None

    def _compensation_requires_approval(self, capability: str) -> bool:
        spec = self.registry.get(capability)
        cs = coerce_compensation(getattr(spec, "compensation", None)) if spec is not None else None
        if cs is None:
            return False
        if cs.requires_approval:
            return True
        # belt and braces for CLEANUP: without the owner-side temporary marker on the UNDO it is HUMAN-approved
        if cs.disposition == "CLEANUP" and cleanup_without_human_problems(spec, self.registry.get):
            return True
        # belt and braces for K2 (registration already rejects it): EVIDENCE_BOUND over an approval-gated undo
        # is never allowed to run without a human
        t = self.registry.get(cs.capability) if (cs.supported and cs.capability) else None
        return bool(cs.authorization_policy == "EVIDENCE_BOUND" and t is not None
                    and getattr(t, "approval_required", False))

    def _compensation_evidence(self, mission_id: str, node_id: str) -> dict:
        """Compensation authorization evidence, folded from the durable event log (never in-memory state).
        ``approved`` = an ApprovalGranted for the node that had not been ApprovalInvalidated at the moment
        its forward execution succeeded. An invalidation AFTER success does not revoke it (the effect ran
        under a valid approval; undoing it is not a widening)."""
        ev: dict = {"executed": False, "capability": None, "approved": False, "compensated_result": None}
        granted, cap_ok = False, None
        for e in self.store.for_mission(mission_id):
            if e.payload.get("node_id") != node_id:
                continue
            if e.type == "ApprovalGranted":
                granted, cap_ok = True, e.payload.get("capability")
            elif e.type == "ApprovalInvalidated":
                granted = False
            elif e.type in ("NodeSucceeded", "BranchSucceeded") and not e.payload.get("late"):
                cap = e.payload.get("capability") or (e.payload.get("receipt") or {}).get("capability")
                res = e.payload.get("result")
                # A staged / failure-shaped / executed=False result that reached NodeSucceeded (e.g. an
                # approval marker let a staged preview through) is NOT proof the effect happened.
                ok = Executor._executed_ok(res)
                ev.update(executed=ok, capability=cap, result=res if ok else None,
                          approved=bool(granted and (cap_ok is None or cap_ok == cap)))
                ev["compensated_result"] = None
            elif e.type == "NodeCompensated":
                ev["compensated_result"] = e.payload.get("result") or {"compensated": True}
        return ev

    @property
    def effective_max_concurrency(self) -> int:
        """The concurrency limit that actually binds — min of the executor pool and the scheduler's
        per-wave release cap. Report this in telemetry/EXPLAIN so the two ceilings can never silently
        diverge (a pool of 8 quietly throttled to 4 by policy is visible, not hidden)."""
        return max(1, min(self.max_concurrency, self.policy.max_concurrency))

    def scheduler_config(self) -> dict:
        """The effective scheduler configuration, recorded at startup and available for EXPLAIN — so a
        runtime that is silently serial (pool defaulted to 1, or a policy cap throttling the pool) is
        VISIBLE, never a guess. This is the guard against another 'implemented but effectively disabled'
        regression: requested vs effective concurrency, the deciding ceiling, and which capabilities carry
        their own conflict semantics are all on the record."""
        pool = self.max_concurrency
        policy_cap = self.policy.max_concurrency
        effective = self.effective_max_concurrency
        keyed = [c.name for c in self.registry.all()
                 if getattr(c, "concurrency_key", "") or getattr(c, "resource_keys", [])
                 or getattr(c, "max_parallelism", None) is not None
                 or getattr(c, "concurrency_mode", "")]
        return {
            "scheduler": type(self.scheduler).__name__,
            "requested_concurrency": pool,           # the executor pool the SDK/env asked for
            "policy_max_concurrency": policy_cap,     # the scheduler's per-wave release cap
            "effective_max_concurrency": effective,   # min(pool, policy) — the limit that actually binds
            "bound_by": ("executor_pool" if pool <= policy_cap else "schedule_policy"),
            "scheduler_policy": ("safe_parallel" if effective > 1 else "serial"),
            "per_operator_limit": dict(self.policy.per_operator_limit),
            "capabilities_with_conflict_semantics": sorted(keyed),
        }

    def _run_lock(self, mission_id: str) -> "threading.RLock":
        with self._run_locks_guard:
            lk = self._run_locks.get(mission_id)
            if lk is None:
                lk = self._run_locks[mission_id] = threading.RLock()
            return lk

    def run(self, mission_id: str, *, principal=None) -> Mission:
        """Drive the mission. One driver at a time per mission: concurrent callers queue and then observe the
        folded state, so a ready node is dispatched once. A ``principal`` is only needed to show who is driving a
        reconstructed mission: the resume grant belongs to the principal that obtained it."""
        self._require_execution_authority(mission_id, principal=principal)     # replay boundary: a reconstructed mission does not run without a grant
        with self._run_lock(mission_id):
            m = self._run_locked(mission_id)
        if m.state in (MissionState.SUCCEEDED, MissionState.FAILED, MissionState.CANCELLED,
                       MissionState.COMPENSATION_FAILED):
            with self._run_locks_guard:                  # finished missions do not keep a lock entry
                self._run_locks.pop(mission_id, None)
        return m

    def _run_locked(self, mission_id: str) -> Mission:
        from .profile import assert_authority  # noqa: PLC0415
        assert_authority(self.authority, where="MissionRuntime.run")   # a guard removed after start is not authorization
        m = self._missions[mission_id]
        # blocked in simulation / needs a human / already finished or cancelled
        if m.state in (MissionState.FAILED, MissionState.COMPENSATION_FAILED,
                       MissionState.SUCCEEDED, MissionState.CANCELLED):
            return m
        self._require_log_integrity(mission_id, "running the mission")
        if self.repo.pending_reconciliation(mission_id) and not self._independent_work(mission_id, self._plans[mission_id]):
            # A dispatched node's outcome is unknown and nothing independent of it can run: wait. Derived from the log (not from
            # `m.state`), so a restart, a suspend/resume or any state overwrite cannot skip it, and it writes nothing while waiting.
            if m.state is not MissionState.WAITING_RECONCILIATION:
                self._set_state(m, MissionState.WAITING_RECONCILIATION)
            return m
        plan = self._plans[mission_id]
        graph = plan.graph
        world = self._world(mission_id)
        self._set_state(m, MissionState.RUNNING)
        self._segments()[str(m.id)] = time.monotonic()      # wall-clock budget counts ACTIVE run time of this driver segment
        # Record the effective scheduler config ONCE per mission (startup telemetry). If this says
        # scheduler_policy=serial when you expected parallel, the ceilings are the reason — on the record.
        if not any(e.get("type") == "SchedulerConfigured" for e in self.repo.timeline(mission_id)):
            self.store.append("SchedulerConfigured", m.id, self.scheduler_config())
        self._settle_recorded(m)
        from .compensation_runner import recover_unfinished  # noqa: PLC0415
        if recover_unfinished(self, m, plan):                     # a saga stopped around a call: a person decides, nothing runs on
            self._fail(m, plan, reason="a compensating action has no recorded result")
            return m
        handled: set = set()                      # dispatched-without-outcome nodes this call already dealt with

        while True:
            if m.state is MissionState.CANCELLED:              # cancelled while running: no further wave is dispatched
                return m
            status = self.repo.node_status(mission_id)
            done = {nid for nid, st in status.items() if st in _TERMINAL}
            approved = self._approved(mission_id, plan)

            if all(n.id in done for n in graph.nodes):
                return self._succeed(m, plan, world)

            limit = self._hard_limit(m, graph, status, ())
            if limit:                                          # deadline / wall-clock: a hard stop before more work starts
                self._block_hard_limit(m, limit)
                return m
            pend = self.repo.pending_reconciliation(mission_id)
            blocked = self._reconciliation_blocked(graph, pend)    # a node awaiting reconciliation + everything downstream of it
            batch = self.scheduler.ready(graph, done, running=set(), policy=self.policy)
            batch = [n for n in batch if n.id not in done and status.get(n.id) != NodeState.FAILED and n.id not in blocked]
            # A side effect the log shows as dispatched with no recorded outcome (the process died, or a result is held for a
            # person) is handled from what is already known before anything else is decided; it is never simply dispatched again.
            waiting, resolved = set(), False
            for n in batch:
                unresolved = self._unresolved_dispatch(mission_id, n.id) if self._sends_as_execution(n) else None
                if unresolved is None:
                    continue
                if n.id in handled:                   # dealt with once and still open: leave it, never fall through to a dispatch
                    waiting.add(n.id)
                    continue
                what = self._resume_dispatched(m, plan, world, n, unresolved)
                if what != "run":
                    handled.add(n.id)
                if what == "waiting":
                    waiting.add(n.id)
                elif what == "resolved":
                    resolved = True
                    break
            if resolved:
                if m.state in (MissionState.FAILED, MissionState.COMPENSATION_FAILED, MissionState.WAITING_HUMAN):
                    return m
                if m.state is MissionState.WAITING_RECONCILIATION and self._independent_work(mission_id, plan):
                    self._set_state(m, MissionState.RUNNING)
                continue
            batch = [n for n in batch if n.id not in waiting]
            self._emit_wave_telemetry(m, graph, done, batch)
            if not batch:
                if self.repo.pending_human(mission_id):
                    self._set_state(m, MissionState.WAITING_HUMAN)
                    return m
                if pend:                                           # only the reconciliation is left: that is a wait, not a failure
                    if m.state is not MissionState.WAITING_RECONCILIATION:
                        self._set_state(m, MissionState.WAITING_RECONCILIATION)
                    return m
                self._set_state(m, MissionState.FAILED)   # blocked, no progress possible
                return m

            # P8: gate each node on an ApprovalDecision (mandatory OR mission-policy OR dynamic risk),
            # not a static flag. An already-approved node runs regardless.
            runnable, gated = [], []
            for n in batch:
                if n.id in approved:
                    unavailable = m.inputs_unavailable and n.capability == m.selected_capability   # fails closed at dispatch
                    if not unavailable and self._approval_changed(m, n, self._resolve_inputs(m, world, n)):
                        # what is about to run is not what the human saw (inputs changed between park and
                        # resume): the approval no longer applies; fail closed and ask again
                        self.store.append("ApprovalInvalidated", m.id,
                                          {"node_id": n.id, "capability": n.capability,
                                           "reason": "inputs changed since approval"})
                        approved = approved - {n.id}
                    else:
                        decision = self.context.resolve(ContextIntent(kind=CHECK_POLICY, node=n, world=world, mission=m, graph=graph)).value
                        if getattr(decision, "denied", False):    # an earlier approval never lifts a DENY that applies now
                            self._block_denied(m, n, decision)
                            return m
                        runnable.append((n, None))        # a human already cleared this node
                        continue
                decision = self.context.resolve(ContextIntent(kind=CHECK_POLICY, node=n, world=world, mission=m, graph=graph)).value
                # mission-policy/v1 — every policy decision is a ledger event (the Decision Ledger),
                # pinning the exact evaluated policy identity onto the mission history for replay.
                if getattr(decision, "policy_digest", ""):
                    self.store.append("PolicyEvaluated", m.id,
                                      {"node_id": n.id, "capability": n.capability,
                                       "policy": decision.policy_ref, "policy_digest": decision.policy_digest,
                                       "effect": decision.explain.get("effect", "allow"),
                                       "matched_rule": decision.explain.get("matched_rule", "")})
                if getattr(decision, "denied", False):    # a policy DENY rule — hard block, no human gate
                    self._block_denied(m, n, decision)
                    return m
                verdict, ares = self._authority_gate(m, n, decision, world, graph=graph)
                if verdict == "authority_denied":
                    self._block_authority(m, n, ares)
                    return m
                (runnable if verdict == "run" else gated).append((n, decision))

            limit = self._hard_limit(m, graph, status, [n for n, _ in runnable])
            if limit:                                          # spend / tokens: never dispatch what would pass the cap
                self._block_hard_limit(m, limit)
                return m
            # Execute the ready wave: independent nodes run concurrently (bounded) when max_concurrency>1,
            # serially when ==1; results commit in deterministic node order either way.
            outcome = self._execute_wave(m, plan, world, [n for n, _ in runnable])
            if outcome is False and m.state is MissionState.WAITING_RECONCILIATION:
                # one node parked for reconciliation. Work that does not depend on it carries on; only its dependents wait.
                if not self._independent_work(mission_id, plan):
                    return m
                self._set_state(m, MissionState.RUNNING)
                continue
            if outcome is False or outcome == "parked":   # a node failed/compensated, or an input needs disambiguation
                return m

            if gated:
                node, decision = gated[0]
                self._park(m, node, decision)
                return m
            if not runnable:
                self._set_state(m, MissionState.FAILED)
                return m

    def _emit_wave_telemetry(self, m: Mission, graph, done: set[str], batch: list) -> None:
        """Make "why was this wave (not) parallel?" auditable (plan §14/§22). Records, per wave: the
        scheduler, the effective ceiling, how many nodes were eligible, how many were released to run
        concurrently (peak_parallel), and — for any held back — the resource/limit reason. Best-effort:
        a scheduler without `explain` (or any error) simply skips telemetry, never blocks the run.

        Only runs when safe-parallel is actually enabled (effective concurrency > 1). In serial mode there
        is no parallelism decision to explain — every node is held by the concurrency cap of 1, not by a
        resource conflict — so the per-wave `explain()` would be pure overhead on the default path (it
        measurably slowed the serial orchestration hot path). The one-shot SchedulerConfigured startup
        record still fires in every mode, so serial runs remain fully observable at zero per-wave cost."""
        if self.effective_max_concurrency <= 1:
            return
        explain = getattr(self.scheduler, "explain", None)
        if explain is None:
            return
        try:
            rows = explain(graph, done, running=set(), policy=self.policy)
        except Exception:  # noqa: BLE001 — telemetry must never break execution
            return
        if not rows:
            return
        serialized = [r for r in rows if r.get("decision") == "serialized"]
        self.store.append("WaveScheduled", m.id, {
            "runtime_scheduler": type(self.scheduler).__name__,
            "max_parallelism": self.effective_max_concurrency,
            "eligible_nodes": len(rows),
            "peak_parallel_nodes": len(batch),
            "serialized_nodes": [r["node"] for r in serialized],
            "serialization_reason": {r["node"]: r["reason"] for r in serialized},
            "explain": rows,
        })

    #: mission-authority/v1. An `AuthorityGuard` (owner/platform-issued, trusted state) that may stand in for an
    #: ORDINARY approval gate when a node's decision is `standing_eligible`. Unset by default: behaviour unchanged.
    authority = None
    #: Non-production only: an explicit, named stand-in for an owner's envelope (see authority_policy.py). None = no such policy.
    test_policy: "AuthorityTestPolicy | None" = None
    #: An action inside a grant's scope but past a limit or tier (ESCALATE) parks as an ordinary human gate. False: it is refused
    #: (authority_denied), for a runtime whose human decision is made elsewhere (for example one plan approval).
    escalation_parks: bool = True
    authority_key = None          # optional callable(mission) -> envelope id

    def _authority_key(self, m: Mission) -> str:
        if callable(self.authority_key):
            return self.authority_key(m)
        try:
            has_own = self.authority.envelopes.get(str(m.id)) is not None
        except (IntegrityError, SelectorError):     # an envelope is there but cannot be read: the guard refuses, never another key's authority
            return str(m.id)
        if has_own:
            return str(m.id)
        p = m.principal
        subject = getattr(p, "subject", None) or getattr(p, "id", None) or (p if isinstance(p, str) else "")
        return f"{m.tenant}:{subject}" if (m.tenant and subject) else ""

    def _action_for(self, m: Mission, node, world: WorldState, inputs: dict | None):
        from .authority import Action  # noqa: PLC0415
        resolved = inputs if inputs is not None else self._resolve_inputs(m, world, node)
        args = {k: v for k, v in resolved.items() if not str(k).startswith("_")}
        cost = getattr(node, "cost", None)
        return Action(capability=node.capability, arguments=args, risk_tier=1 if node.side_effecting else 0,
                      side_effecting=bool(node.side_effecting), cost_usd=float(getattr(cost, "usd", 0.0) or 0.0),
                      tokens=int(getattr(cost, "tokens", 0) or 0))

    def _authority_gate(self, m: Mission, node, decision, world: WorldState, *, graph=None, inputs: dict | None = None,
                        attempt: int | None = None):
        """THE decision for one node, shared by serial nodes and fork branches so the execution topology cannot
        change the security outcome. Order: DENY -> mandatory approval -> standing grant -> ordinary approval -> run.
        Returns (verdict, authority_decision) with verdict one of
          "run"              execute now (no gate, or the owner's standing grant / envelope covers it)
          "park"             a human gate (ordinary approval, or the envelope needs extending)
          "authority_denied" production only: the envelope does not allow this action (hard stop)
        The policy DENY is handled by the caller before this is reached (`decision.denied`)."""
        from .authority import Decision, Standing, Verdict  # noqa: PLC0415
        from .types import ApprovalRule  # noqa: PLC0415
        created = next((e for e in self.store.for_mission(m.id) if e.type == "MissionCreated"), None)
        if not self._gateway_origin_valid(m, created):
            return "authority_denied", Decision(Verdict.DENY, "gateway_authority_changed",
                                                "the delegating gateway authority changed")
        guard = self.authority
        if decision.required:
            # a mandatory / un-migrated / legacy gate is never offered to the guard (standing_eligible is False)
            if guard is None or not getattr(decision, "standing_eligible", False) or not m.tenant:
                return "park", None
            res = self._authorize(m, node, decision, world, inputs, Standing(decision.risk_fired, decision.risk_waivable), attempt)
            return ("run" if res is not None and res.allowed else "park"), res
        # The same rule in every profile: the owner's envelope decides. Only when the mission has NO envelope does the
        # profile matter, and then only as an explicit, recorded test policy (never an ambient allow).
        if guard is not None:
            res = self._authorize(m, node, decision, world, inputs, None, attempt)
            if res is not None and res.allowed:
                return "run", res
            if res is not None and res.verdict is Verdict.ESCALATE and self.escalation_parks:
                decision.required = True                # the envelope must be extended: ordinary human gate
                decision.rules = list(decision.rules) + [ApprovalRule.AUTHORITY.value]
                if graph is not None and not decision.packet:
                    decision.packet = self.policy_plane._packet(node, m, decision.risk, decision.rules, graph)
                return "park", res
            if res is None or res.rule != "no_authority" or self._production():
                return "authority_denied", res
        elif self._production():
            return "authority_denied", None
        return self._local_authority(m, node, decision)

    def _live_authority(self, m: Mission, node, inputs: dict):
        """The authority decision for this action RIGHT NOW, with no counter touched: the owner's envelope when the mission has one
        (revocation, expiry, delegation chain, scope), else the profile's fallback (production: none; otherwise an explicit test
        policy for a side effect). Read at the moment it is needed; nothing here is remembered from the gate or from an approval."""
        from .authority import Decision, Verdict  # noqa: PLC0415
        guard = self.authority
        if guard is not None and m.tenant:
            key = self._authority_key(m)
            if key:
                action = self._action_for(m, node, self._world(m.id), inputs)
                res = guard.check(key, m.tenant, action)
                if res.rule != "no_authority":
                    edited = self._edited_action(action, inputs)
                    if edited is not None and res.verdict is not Verdict.DENY:
                        other = guard.check(key, m.tenant, edited)       # both the action as planned and as edited must pass
                        if other.verdict is not Verdict.ALLOW:
                            return other
                    return res
        if self._production():
            return Decision(Verdict.DENY, "no_authority", "no authority envelope covers this mission")
        if not node.side_effecting:
            return Decision(Verdict.ALLOW, "read_only", "no side effect to authorise")
        tp = self._active_test_policy()
        if tp is not None and tp.permits(node.capability):
            return Decision(Verdict.ALLOW, "test_policy", f"allowed by test policy {tp.name}")
        return Decision(Verdict.DENY, "no_authority",
                        "no authority envelope covers this mission and no explicit test policy lists this capability")

    def _edited_action(self, action, inputs: dict):
        """``action`` with the values a person's approval changed, as the handler receives them in ``_approval``; None when
        the approval changed none."""
        marker = inputs.get("_approval")
        if not isinstance(marker, dict):
            return None
        changed = {k: v for k, v in marker.items()
                   if k not in _MARKER_KEYS and not str(k).startswith("_") and not is_approval_key(k)}
        return replace(action, arguments={**action.arguments, **changed}) if changed else None

    def _is_approved(self, m: Mission, node) -> bool:
        """Is there an approval for this node that is honoured NOW (not invalidated, and for a rebuilt mission bound and
        unexpired)? A historical ``ApprovalGranted`` alone is not enough."""
        return node.id in self._approved(m.id, self._plans.get(m.id))

    def _execution_refusal(self, m: Mission, node, inputs: dict, *, phase: str = "dispatch", approved: "bool | None" = None):
        """None when this action is inside current authority; else the refusing Decision, already recorded with its reason.

        Called immediately before each dispatch, AFTER the gate and any approval, on every execution path. A human approval is not
        authority: it can satisfy an ESCALATE (a limit or tier the owner may extend: that is what asking a human is for) but never
        a DENY (revoked, expired, forbidden, out of scope, no envelope)."""
        from .authority import Verdict  # noqa: PLC0415
        approved = self._is_approved(m, node) if approved is None else approved
        res = self._grant_refusal(m, node)            # the mission's stored grants: no approval or envelope overrides them
        if res is not None:
            self._record_refusal(m, node, res, approved, phase)
            return res
        res = self._live_authority(m, node, inputs)
        if res.allowed or (res.verdict is Verdict.ESCALATE and approved):
            return None
        self._record_refusal(m, node, res, approved, phase)
        return res

    def _recorded_grants(self, mission_id: str, events: "list | None" = None) -> "list[str] | None":
        """The grants this mission was created with, as its log records them (``MissionCreated``, or ``GrantsRestored``
        for a log that predates grant recording), with every audited ``PolicyChanged`` folded in. None when the log
        records none. The in-memory ``Mission.policy_refs`` is never the source: changing that list cannot widen what runs."""
        grants: "list[str] | None" = None
        for e in (self.store.for_mission(mission_id) if events is None else events):
            grants = _fold_grants(grants, e)
        return grants

    def _grants_in_force(self, m: Mission) -> "list[str] | None":
        """The grants a dispatch runs under, recorded with it as the snapshot its undo may later use: the grants the log records
        (``_recorded_grants``) that the live mission also holds. Both must cover a step (``_grant_refusal``), and the live grants
        can be narrower than the log (``rehydrate(policy_refs=...)`` narrows them without writing to the log)."""
        recorded = self._recorded_grants(m.id)
        if recorded is None:
            return None
        live = set(m.policy_refs or [])
        return list(dict.fromkeys(g for g in recorded if g in live))     # each grant once: a snapshot never repeats one

    def _gateway_origin_valid(self, m: Mission, created) -> bool:
        """A gateway mission may never switch envelope, caller or authority mode on replay or dispatch."""
        if created is None or "gateway_origin" not in created.payload:
            return True
        origin = created.payload["gateway_origin"]
        if (not isinstance(origin, dict) or not m.tenant or not m.principal
                or origin.get("tenant") != m.tenant or origin.get("subject") != m.principal):
            return False
        if "authority_key" not in origin:
            return self.authority is None and "authority_digest" not in origin
        key = origin["authority_key"]
        guard = self.authority
        if (guard is None or callable(self.authority_key) or key != f"{m.tenant}:{m.principal}"
                or self._authority_key(m) != key):
            return False
        env = guard.envelopes.get(key)
        return bool(env and env.tenant == m.tenant and env.principal == m.principal
                    and env.mission_id == key and env.digest() == origin.get("authority_digest"))

    def _grant_refusal(self, m: Mission, node, *, grants_at_dispatch: "list[str] | None" = None,
                       also_bound: frozenset = frozenset()):
        """The execution-boundary grant check, made immediately before every dispatch (serial, concurrent wave,
        fork/join branch, and every retry or resume, since each goes through ``_execution_refusal``). The node runs only
        if its capability is registered and BOTH the grants recorded in the log and the live mission's grants cover it
        under ``grants.permits``. None when it may run, else a DENY Decision. Nothing is remembered from compile time.

        ``grants_at_dispatch`` (an undo or a compensation read-back only, see ``_undo_refusal`` and ``_probe_refusal``): the
        grants recorded with the forward step's dispatch stand in for both the recorded and the live grants; every other check
        is unchanged. ``also_bound``: a read-back of a bound mission's step belongs to that binding."""
        from .authority import Decision, Verdict  # noqa: PLC0415
        from .grants import WILDCARD, missing, permits  # noqa: PLC0415
        cap = self.registry.get(node.capability) if callable(getattr(self.registry, "get", None)) else None
        if cap is None:
            return Decision(Verdict.DENY, "grant_unresolved",
                            f"capability {node.capability!r} is not registered: no grant can authorise it")
        events = list(self.store.for_mission(m.id))      # read once: every recorded fact below comes from this one read
        stored = self._recorded_grants(m.id, events) if grants_at_dispatch is None else list(grants_at_dispatch)
        if stored is None:
            return Decision(Verdict.DENY, "no_grants",
                            "the mission's log records no grants: nothing it could run was ever granted")
        only = self._recorded_capabilities(m.id, events)
        for source, names in (("recorded", only), ("live", list(m.allowed_capabilities or []) or None)):
            if names is not None and node.capability not in names:
                return Decision(Verdict.DENY, "capability_not_allowed",
                                f"capability {node.capability!r} is not in the mission's {source} allowed_capabilities")
        bound = self._bound_capabilities(m, events)
        if bound is not None and node.capability not in bound | also_bound:
            # a bound mission runs its bound capability (and that capability's declared undo) and nothing else, forks included
            return Decision(Verdict.DENY, "capability_not_allowed",
                            f"capability {node.capability!r} is not the capability this mission is bound to ({sorted(bound)})")
        live = list(m.policy_refs or []) if grants_at_dispatch is None else stored
        created = next((e for e in events if e.type == "MissionCreated"), None)
        if not self._gateway_origin_valid(m, created):
            return Decision(Verdict.DENY, "gateway_authority_changed", "the delegating gateway authority changed")
        body = (created.payload.get("policy_body") if created is not None else None) or {}
        try:
            policy_sets = (("recorded MissionPolicy", self._policy_grants(body)),
                           ("live MissionPolicy", self._policy_grants(getattr(m, "policy", None))))
        except Exception as e:  # noqa: BLE001 — a policy whose grants cannot be read authorises nothing
            return Decision(Verdict.DENY, "grant_invalid", f"the mission's MissionPolicy grants cannot be read: {e}")
        # re-checked here rather than trusted from creation: a mission that reached this point by any other path (a log
        # written elsewhere, a changed registry, an altered live object) is held to the same admission rule
        for source, grants in (("recorded", stored), ("live", live)) + policy_sets:
            problem = self._grants_problem(grants)
            if problem:
                return Decision(Verdict.DENY, "grant_invalid", f"the mission's {source} grants are not valid: {problem}")
        for source, grants in policy_sets:
            if grants and set(grants) - set(stored):
                return Decision(Verdict.DENY, "grant_invalid",
                                f"the {source} names grant(s) {sorted(set(grants) - set(stored))} the mission's log does not")
        for source, grants in (("recorded" if grants_at_dispatch is None else "dispatch-time", stored), ("live", live)) \
                + tuple(p for p in policy_sets if p[1]):
            if not permits(cap, grants):
                why = ("'*' is not honoured without the development opt-in" if WILDCARD in grants
                       else f"missing grant(s) {missing(cap, grants)}")
                return Decision(Verdict.DENY, "grant_denied",
                                f"capability {node.capability!r} is not covered by the mission's {source} grants: {why}")
        out = getattr(node, "produces", "") or ""
        if out and cap.side_effecting:
            # the binding may not have widened what runs because a grant was missing (see compiler._assert_binding_does_not_widen):
            # a side effect runs only for an outcome its capability declares, and never in place of a withheld read-only provider
            providers = self.registry.providing(out) if callable(getattr(self.registry, "providing", None)) else []
            withheld = [c for c in providers if not permits(c, stored)]
            if out not in (cap.provides or []) or (withheld and not all(c.side_effecting for c in withheld)):
                return Decision(Verdict.DENY, "binding_widened",
                                f"side-effecting {node.capability!r} stands in for '{out}', whose declared provider(s) "
                                f"{[c.name for c in withheld] or '(none)'} this mission's grants do not cover")
        if WILDCARD in stored:
            self.store.append("WildcardGrantUsed", m.id, {"node_id": node.id, "capability": node.capability,
                                                          "opt_in": "AGENTIC_OS_DEV_WILDCARD_GRANTS"})
        return None

    def _validated_grants(self, policy_refs) -> list[str]:
        """Grants a caller is creating a mission with, checked against the registry (``grants.validate``). An empty list
        is accepted here (such a mission is recorded and then blocked, because nothing can run); the HTTP API requires
        at least one. A '*' is accepted only under the development opt-in, and is then logged."""
        from .grants import WILDCARD, validate  # noqa: PLC0415
        refs = validate(policy_refs, self.registry, require=False)
        if WILDCARD in refs:
            import logging  # noqa: PLC0415
            logging.getLogger(__name__).warning("mission created with the wildcard grant under "
                                                "AGENTIC_OS_DEV_WILDCARD_GRANTS (development only)")
        return refs

    def _admitted_grants(self, policy_refs, policy=None) -> list[str]:
        """The single admission check for a new mission's grants. ``policy_refs`` is validated (``_validated_grants``). A
        MissionPolicy's own ``grants`` are validated the same way and must each be named in ``policy_refs``: a policy can narrow
        what the mission runs (see ``_grant_refusal``) and never add a grant. An empty ``MissionPolicy.grants`` adds no grant and
        no restriction. Raises InvalidGrants."""
        from .grants import InvalidGrants, validate  # noqa: PLC0415
        try:
            refs = self._validated_grants(policy_refs)
            pg = self._policy_grants(policy)
            if pg:
                pg = validate(pg, self.registry, require=False)
                extra = sorted(set(pg) - set(refs))
                if extra:
                    raise InvalidGrants(f"the MissionPolicy grants {extra}, which policy_refs does not: a policy cannot add a "
                                        "grant; name every grant in policy_refs")
        except InvalidGrants as e:
            import logging  # noqa: PLC0415
            logging.getLogger(__name__).warning("mission creation refused for its grants: %s", e)    # never silent
            raise
        return refs

    @staticmethod
    def _policy_grants(policy) -> list[str]:
        """A MissionPolicy's grants as a list ([] for no policy). A policy whose grants are not a list of names is refused."""
        if policy is None:
            return []
        from .grants import InvalidGrants  # noqa: PLC0415
        raw = policy.get("grants") if isinstance(policy, dict) else getattr(policy, "grants", ())
        if raw is None:
            return []
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple, set, frozenset)):
            raise InvalidGrants("a MissionPolicy's grants must be a list of grant names")
        return list(raw)

    def _grants_problem(self, grants) -> "str | None":
        """Why ``grants`` would not be admitted now (unknown to this registry, or malformed), else None. '*' is left to
        ``permits`` (honoured only under the development opt-in), so a recorded wildcard is reported as not honoured."""
        from .grants import WILDCARD, InvalidGrants, validate  # noqa: PLC0415
        if WILDCARD in grants and len(set(grants)) > 1:
            return "wildcard_combined: '*' is recorded together with other grants"
        try:
            validate([g for g in grants if g != WILDCARD], self.registry, require=False)
        except InvalidGrants as e:
            return str(e)
        return None

    def _validated_capabilities(self, names) -> list[str]:
        """An explicit capability allow-list: each name must be a registered capability (unknown names are refused). None means no
        allow-list. An explicit EMPTY list is refused: it would otherwise read as no restriction at all."""
        if names is None:
            return []
        from .grants import InvalidGrants  # noqa: PLC0415
        if isinstance(names, (str, bytes)) or not isinstance(names, (list, tuple, set, frozenset)):
            raise InvalidGrants("allowed_capabilities must be a list of capability names")
        if not names:
            import logging  # noqa: PLC0415
            msg = ("allowed_capabilities is empty: name the capabilities the mission may use, or omit allowed_capabilities "
                   "for no capability restriction (an empty list is not 'everything')")
            logging.getLogger(__name__).warning("mission creation refused: %s", msg)
            raise InvalidGrants(msg)
        out = list(dict.fromkeys(names))
        get = getattr(self.registry, "get", None)
        unknown = [n for n in out if not isinstance(n, str) or not callable(get) or get(n) is None]
        if unknown:
            raise InvalidGrants(f"unknown capability name(s) in allowed_capabilities: {unknown}")
        return out

    def _recorded_capabilities(self, mission_id: str, events: "list | None" = None) -> "list[str] | None":
        created = next((e for e in (self.store.for_mission(mission_id) if events is None else events) if e.type == "MissionCreated"), None)
        rec = created.payload.get("allowed_capabilities") if created is not None else None
        return list(rec) if isinstance(rec, list) and rec else None

    def _record_refusal(self, m: Mission, node, res, approved: bool, phase: str = "dispatch") -> None:
        import logging  # noqa: PLC0415
        logging.getLogger(__name__).warning("mission %s: %s of %r refused (%s): %s", m.id, phase, node.capability, res.rule, res.reason)
        self.store.append("ExecutionAuthorityRefused", m.id, {
            "node_id": node.id, "capability": node.capability, "phase": phase, "approved": approved,
            "verdict": res.verdict.value, "rule": res.rule, "reason": res.reason, "envelope_digest": res.envelope_digest})

    def _production(self) -> bool:
        from .profile import is_production  # noqa: PLC0415
        return is_production()

    def _active_test_policy(self) -> "AuthorityTestPolicy | None":
        """The explicit test policy in force, or None. Never in production, whatever the class or instance says."""
        return None if self._production() else self.test_policy

    def _local_authority(self, m: Mission, node, decision):
        """No envelope covers this mission, outside production. A node with no side effect runs (nothing to authorise). A
        side effect runs only under an explicit test policy that lists its capability; otherwise it is refused."""
        from .authority import Decision, Verdict  # noqa: PLC0415
        if not node.side_effecting:
            return "run", None
        tp = self._active_test_policy()
        if tp is not None and tp.permits(node.capability):
            self._note_test_policy(m)
            self.store.append("TestPolicyAuthorized", m.id, {"node_id": node.id, "capability": node.capability, "phase": "execute",
                                                             "policy": tp.name, "digest": tp.digest()})
            return "run", Decision(Verdict.ALLOW, "test_policy", f"allowed by test policy {tp.name}")
        why = ("no authority envelope covers this mission and no explicit test policy is configured: side effects are refused"
               if tp is None else f"test policy {tp.name!r} does not list {node.capability}: side effects are refused")
        res = Decision(Verdict.DENY, "no_authority", why)
        self.store.append("AuthorityDeclined", m.id, {"node_id": node.id, "capability": node.capability, "rules": list(decision.rules),
                                                      "verdict": res.verdict.value, "rule": res.rule, "reason": why, "amendment": None})
        return "authority_denied", res

    def _note_test_policy(self, m: Mission) -> None:
        """Record the test policy in force once per mission (name, reason, scope, digest)."""
        tp = self._active_test_policy()
        if tp is None or any(e.type == "TestPolicyActive" for e in self.store.for_mission(m.id)):
            return
        self.store.append("TestPolicyActive", m.id, {**tp.to_record(), "digest": tp.digest()})

    def authority_posture(self) -> dict:
        """What authorises side effects in this runtime: the profile, whether an envelope guard is wired, and the explicit test
        policy if one is in force (name, reason, scope, digest). For status endpoints and startup logs."""
        from .profile import profile  # noqa: PLC0415
        tp = self._active_test_policy()
        return {"profile": profile(), "guard_configured": self.authority is not None,
                "guard_durable": bool(getattr(self.authority, "durable", False)),
                "test_policy": ({**tp.to_record(), "digest": tp.digest()} if tp is not None else None)}

    def _authority_basis(self, mission_id: str) -> list:
        """What authorised this mission's actions, folded from its log: ``envelope`` and/or ``test_policy:<name>``."""
        basis: list = []
        for e in self.store.for_mission(mission_id):
            b = ""
            if e.type in ("ScopeAuthorized", "StandingGrantApplied"):
                b = "envelope"
            elif e.type == "TestPolicyAuthorized":
                b = f"test_policy:{e.payload.get('policy', '')}"
            if b and b not in basis:
                basis.append(b)
        return basis

    def _authorize(self, m: Mission, node, decision, world: WorldState, inputs, standing, attempt=None):
        """Evaluate the exact effective action against the owner's envelope and reserve its counters atomically."""
        from .authority import Decision, Verdict  # noqa: PLC0415
        key = self._authority_key(m) if m.tenant else ""
        base = {"node_id": node.id, "capability": node.capability, "rules": list(decision.rules),
                "policy_digest": getattr(decision, "policy_digest", "")}
        if not key:
            res = Decision(Verdict.DENY, "no_authority", "no authority is recorded for this mission")
        else:
            action = self._action_for(m, node, world, inputs)
            n = attempt if attempt is not None else self._attempt_number(m, node)
            lease_id = f"{m.id}:{node.id}:a{n}"          # one reservation per node attempt: a re-evaluated gate never recounts
            res = self.authority.authorize(key, m.tenant, action, standing, lease_id=lease_id,
                                           lease_meta=self._lease_meta(m, node, n, action))
            if res.allowed:
                self._leases()[(str(m.id), node.id)] = (res.lease_id, bool(node.side_effecting), res.envelope_digest, n)
            base["inputs_digest"] = self._node_inputs_digest(m, world, node)
        base["envelope_digest"] = res.envelope_digest
        if res.allowed:
            self.store.append("StandingGrantApplied" if standing is not None else "ScopeAuthorized", m.id,
                              {**base, "grant_index": res.grant_index})
        else:
            self.store.append("StandingGrantDeclined" if standing is not None else "AuthorityDeclined", m.id,
                              {**base, "verdict": res.verdict.value, "rule": res.rule, "amendment": res.amendment})
        return res

    def _attempt_number(self, m: Mission, node) -> int:
        """The attempt a new dispatch of this node would be. An earlier attempt whose reservation still says the call was (or,
        for a side effect, definitely was) sent keeps its number: its reservation is found again, its single dispatch is seen
        as taken and the node is parked, never sent again. Only a released reservation lets the next attempt take a new id."""
        n = int(getattr(node, "attempts", 0) or 0)
        if n > 0:
            prior = self.authority.lease(f"{m.id}:{node.id}:a{n}")
            held = ("dispatched", "unknown", "settled") if node.side_effecting else ("dispatched", "unknown")
            if prior is not None and prior["state"] in held:
                return n
        return n + 1

    def _lease_meta(self, m: Mission, node, attempt: int, action) -> dict:
        return {"kind": "mission", "mission_id": str(m.id), "node_id": node.id, "attempt": attempt, "operator": node.operator,
                "idempotency_key": getattr(node, "idempotency_key", "") or "",
                "action_sha256": self._inputs_digest(dict(action.arguments))}     # what this reservation was priced on

    # ── the reservation behind every side-effecting dispatch ──────────────────────────────────────────────
    def _dispatch_reservation(self, m: Mission, node, inputs: dict, approved: bool, attempt: "int | None" = None) -> tuple:
        """Hold the ledger reservation for the dispatch about to happen, whatever cleared the node (the envelope, a standing
        grant, a person, a rebuilt log). Returns ``(status, decision)``:

          "ok"           a reservation is held, or none applies (no guard, or no side effect)
          "unaccounted"  outside production only: no envelope covers the mission and the explicit test policy lists the
                         capability (that policy keeps no counters)
          "refused"      ``decision`` says why: a full limit, or no authority

        A reservation taken at the gate is kept unless the action changed since; one that was never dispatched and was priced
        on other values is returned and taken again."""
        from .authority import Decision, Verdict  # noqa: PLC0415
        if self._requires_external_readback(node) and not (
                self.authority and self.probe_refs and self.probe_refs.adapters_for(node.capability)):
            self._lease_failed(m, node.id, ran=False)
            return "refused", Decision(Verdict.DENY, "readback_unavailable",
                                       "an external write requires a ledger and independent read-back")
        guard = self.authority
        if guard is None or not node.side_effecting:
            return "ok", None
        action = self._action_for(m, node, self._world(m.id), inputs)
        action = self._edited_action(action, inputs) or action
        digest = self._inputs_digest(dict(action.arguments))

        def stale(rec) -> bool:
            priced = (rec.get("meta") or {}).get("action_sha256")
            return rec["state"] == "reserved" and bool(priced) and priced != digest

        slot = (str(m.id), node.id)
        ent = self._lease_of(m, node.id)
        if ent and attempt is not None and ent[3] != attempt:      # another attempt's reservation never covers this one
            self._leases().pop(slot, None)
            ent = None
        if ent:
            rec = guard.lease(ent[0])
            if rec is not None and rec["state"] != "released" and not stale(rec):
                return "ok", None            # reserved: dispatch it. Anything later: the single dispatch refuses it.
            if rec is not None:
                guard.release(ent[0])
            self._leases().pop(slot, None)
        res = Decision(Verdict.DENY, "no_authority", "no authority is recorded for this mission")
        key = self._authority_key(m) if m.tenant else ""
        if key:
            n = attempt if attempt is not None else self._attempt_number(m, node)
            lease_id = f"{m.id}:{node.id}:a{n}"
            prior = guard.lease(lease_id)
            if prior is not None and stale(prior):
                guard.release(lease_id)
            res = guard.authorize(key, m.tenant, action, None, lease_id=lease_id, lease_meta=self._lease_meta(m, node, n, action),
                                  **({"approved": True} if approved else {}))
            if res.allowed:
                self._leases()[slot] = (res.lease_id, True, res.envelope_digest, n)
                self.store.append("ScopeAuthorized", m.id, {
                    "node_id": node.id, "capability": node.capability, "rules": [], "policy_digest": "",
                    "inputs_digest": self._inputs_digest({k: v for k, v in inputs.items() if k not in ("_approval", "_node")}),
                    "envelope_digest": res.envelope_digest, "grant_index": res.grant_index, "phase": "dispatch", "approved": approved})
                return "ok", res
        if res.rule == "no_authority":
            tp = self._active_test_policy()
            if tp is not None and tp.permits(node.capability):
                return "unaccounted", None
        return "refused", res

    def _refuse_dispatch(self, m: Mission, plan: ExecutionPlan, node, res, approved: bool) -> bool:
        """No reservation could be taken, so nothing is sent. A limit the owner could extend goes back to a person (an
        approval already given did not extend it, and does not run the node later by itself); anything else stops."""
        from .authority import Verdict  # noqa: PLC0415
        from .types import ApprovalRule  # noqa: PLC0415
        self._record_refusal(m, node, res, approved)
        if res.verdict is not Verdict.ESCALATE or not self.escalation_parks:
            self._block_authority(m, node, res)
            return False
        if approved:
            self.store.append("ApprovalInvalidated", m.id, {"node_id": node.id, "capability": node.capability,
                                                            "reason": f"authority_limit: {res.rule}"})
        decision = self.context.resolve(ContextIntent(kind=CHECK_POLICY, node=node, world=self._world(m.id), mission=m,
                                                      graph=plan.graph)).value
        decision.required = True
        decision.rules = list(decision.rules) + [ApprovalRule.AUTHORITY.value]
        if not decision.packet:
            decision.packet = self.policy_plane._packet(node, m, decision.risk, decision.rules, plan.graph)
        self._park(m, node, decision)
        return False

    def _refuse_unreserved(self, m: Mission, node, approved: bool) -> None:
        from .authority import Decision, Verdict  # noqa: PLC0415
        res = Decision(Verdict.DENY, "no_reservation", "a side effect is dispatched only under a ledger reservation, and none is held")
        self._record_refusal(m, node, res, approved)
        self._block_authority(m, node, res)

    def _claim_dispatch(self, m: Mission, plan: ExecutionPlan, node, inputs: dict, status: str, approved: bool) -> "dict | None":
        """Win the reservation's single dispatch and record NodeDispatched. Returns the inputs to send, or None when this node
        must not be sent (already dispatched: parked; a side effect with no reservation under a guard: stopped).

        The reservation is taken BEFORE the dispatch is recorded: a refused re-dispatch must not look like another attempt, or
        the attempt count (restored from these events on restart) would drift and miss the unresolved reservation."""
        # A reservation or the other members of a wave can outlive the grant.
        if approved and not self._check_approval_dispatch(m, node, inputs, approved):
            self._lease_failed(m, node.id, ran=False)
            return None
        claims = self._lease_dispatched(m, node, inputs)
        if claims is None:
            if self._lease_of(m, node.id) is not None:
                self._refuse_redispatch(m, plan, node)
                return None
            if self.authority is not None and node.side_effecting and status != "unaccounted":
                self._refuse_unreserved(m, node, approved)
                return None
        # the grants in force for this dispatch are recorded with it: the only authority the step's undo may later use (_undo_refusal)
        self.store.append("NodeDispatched", m.id, {"node_id": node.id, "capability": node.capability,
                                                   "grants": self._grants_in_force(m)})
        return {**inputs, "_exec_auth": claims} if claims else inputs       # the operator client signs these into a bound token

    # ── what the log says about a dispatch that has no outcome yet ──────────────────────────────────────────
    def _unresolved_dispatch(self, mission_id: str, node_id: str) -> "dict | None":
        """The latest dispatch of this node for which the log records no outcome, else None: ``attempt``, the failed
        verification that followed it (``verification``), whether a person overrode that, whether its gate is open."""
        count, found = 0, None
        for e in self.store.for_mission(mission_id):
            p = e.payload
            if p.get("node_id") != node_id:
                continue
            if e.type == "NodeDispatched":
                count += 1
                found = {"attempt": count, "verification": None, "overridden": False, "gate_open": False}
            elif found is None:
                continue
            elif e.type in _DISPATCH_OUTCOMES or (e.type == "ReconciliationResolved" and p.get("executed") is False):
                found = None
            elif e.type == "VerificationFailed":
                found["verification"] = dict(p)
            elif e.type == "VerificationOverridden":
                found["overridden"] = True
            elif e.type == "NodeParked" and (p.get("human_task") or {}).get("kind") == "verification":
                found["gate_open"] = True
            elif e.type == "NodeResumed":
                found["gate_open"] = False
        return found

    def _steps_without_outcome(self, mission_id: str) -> list:
        """Steps of this mission (plan nodes and fork branches) that the log shows as sent, or waiting for reconciliation, with no outcome."""
        events = list(self.store.for_mission(mission_id))
        out = [n for n in dict.fromkeys(e.payload.get("node_id") for e in events if e.type == "NodeDispatched")
               if self._unresolved_dispatch(mission_id, n)]
        started: dict = {}
        for e in events:
            key = (e.payload.get("fork_id"), e.payload.get("branch_id"))
            if e.type == "BranchStarted":
                started[key] = e.payload.get("node_id")
            elif e.type in ("BranchSucceeded", "BranchFailed", "BranchCancelled"):
                started.pop(key, None)
        out += [n for n in started.values() if n not in out]
        out += [p["node_id"] for p in self.repo.pending_reconciliation(mission_id) if p["node_id"] not in out]
        return out

    def _resume_dispatched(self, m: Mission, plan: ExecutionPlan, world: WorldState, node, unresolved: dict) -> str:
        """Decide what happens to a side-effecting node that was dispatched and has no recorded outcome. Nothing here sends it.

          A ledger release alone cannot clear a dispatch. ReconciliationResolved closes it in the log.
          "waiting"   its result is held for a person to accept or reject
          "resolved"  an outcome was recorded from what the log holds, or the node was parked for reconciliation"""
        attempt = unresolved["attempt"]
        check = unresolved["verification"]
        if check is not None:
            if check.get("decision") == VerificationDecision.REJECT.value:         # rejected, then the process stopped
                self._settle_attempt(m.id, node.id, attempt)
                self._saga(m, plan, world)
                self._fail(m, plan, reason=f"verification rejected {node.capability}")
                return "resolved"
            if not unresolved["overridden"]:
                if not unresolved["gate_open"]:
                    self._park_verification(m, node, VerificationResult(decision=VerificationDecision.ESCALATE,
                                                                        checks=check.get("checks") or []))
                return "waiting"
            if "result" in check:                                  # a person accepted the result of the call already made
                # A human can accept an assertion failure only for the result independently
                # confirmed before the gate. The adapter may be offline by the time we restart.
                if self._held_readback_valid(m, node, attempt, check):
                    self._settle_attempt(m.id, node.id, attempt)
                    self._finish(m, plan, world, node, check["result"], reviewed=True)
                    return "resolved"
                # Missing or inconsistent evidence falls through to normal reconciliation.
        if self.authority is None:
            self._refuse_redispatch(m, plan, node)
            return "resolved"
        lease_id = f"{m.id}:{node.id}:a{attempt}"
        lease = self.authority.lease(lease_id)
        if lease is None:                                          # the log shows a dispatch that holds no reservation
            key = (self._authority_key(m) if m.tenant else "") or str(m.id)
            action = self._action_for(m, node, world, None)
            self.authority.record_unreserved(
                key, lease_id, {"actions": 1.0, "usd": action.cost_usd, "tokens": float(action.tokens)},
                {**self._lease_meta(m, node, attempt, action), "capability": node.capability, "tenant": m.tenant,
                 "side_effecting": True, "dispatched_at": time.time(), "recorded_from": "log: dispatched with no reservation"})
        elif lease["state"] == "reserved":
            self.authority.dispatch_once(lease_id)
            self.authority.unknown(lease_id)
        digest = ((lease or {}).get("meta") or {}).get("envelope_digest", "")
        self._leases()[(str(m.id), node.id)] = (lease_id, True, digest, attempt)
        self._refuse_redispatch(m, plan, node)
        return "resolved"

    def _settle_attempt(self, mission_id: str, node_id: str, attempt: int) -> None:
        if self.authority is None:
            return
        lease_id = f"{mission_id}:{node_id}:a{attempt}"
        lease = self.authority.lease(lease_id)
        if lease is not None and lease["state"] in ("dispatched", "unknown"):
            self.authority.settle(lease_id)

    def _settle_recorded(self, m: Mission) -> None:
        """A success the log records whose reservation is still open (the process stopped between the two): the log is the
        proof, so settle it."""
        if self.authority is None:
            return
        sent: dict = {}
        recorded: dict = {}
        for e in self.store.for_mission(m.id):
            nid = e.payload.get("node_id")
            if e.type == "NodeDispatched":
                sent[nid] = sent.get(nid, 0) + 1
            elif e.type == "NodeSucceeded" and sent.get(nid):
                recorded[nid] = sent[nid]
        for nid, attempt in recorded.items():
            self._settle_attempt(m.id, nid, attempt)

    # ── reservation lifecycle: RESERVED -> DISPATCHED -> SETTLED | RELEASED | UNKNOWN ─────────────────
    # The ledger enforces the state machine atomically and idempotently; these hooks only say what happened.
    # Rule: anything that may have left the building is never released by the runtime itself - it is settled
    # (confirmed executed), reconciled (confirmed not executed) or kept UNKNOWN for an independent check.
    def _leases(self) -> dict:
        return self.__dict__.setdefault("_authority_leases", {})

    def _dispatched_leases(self) -> dict:
        return self.__dict__.setdefault("_authority_dispatched", {})

    def _lease_of(self, m: Mission, node_id: str):
        return self._leases().get((str(m.id), node_id)) if self.authority is not None else None

    def _lease_dispatched(self, m: Mission, node, inputs: "dict | None" = None) -> "dict | None":
        """Mark the reservation DISPATCHED and, only for the caller that wins that transition, return the claims an
        execution authorization is minted from. A re-dispatch of an already-dispatched reservation (a retry after a
        timeout, a re-dispatch after a restart) gets None: it cannot obtain a second authorization to repeat the effect."""
        ent = self._lease_of(m, node.id)
        if not ent or not self.authority.dispatch_once(ent[0]):
            return None
        self._dispatched_leases()[(str(m.id), node.id)] = ent[0]       # which reservation THIS dispatch used (see _superseded)
        ref = self._effect_ref(node.capability, inputs)
        required = self._requires_external_readback(node)
        self.authority.annotate(ent[0], dispatched_at=time.time(), execution_id=getattr(node, "idempotency_key", "") or None,
                                idempotency_key=getattr(node, "idempotency_key", "") or None, effect_ref=ref or None,
                                **({"readback_required": True} if required else {}))
        return {"lease_id": ent[0], "tenant": m.tenant, "mission_id": str(m.id), "node_id": node.id,
                "attempt": ent[3], "envelope_digest": ent[2]}

    def _effect_ref(self, capability: str, inputs: "dict | None") -> dict:
        """What identifies this effect at the provider, if a probe registry is attached (`self.probe_refs`): recorded in the reservation at dispatch."""
        reg = getattr(self, "probe_refs", None)
        return reg.effect_ref(capability, inputs) if reg is not None else {}

    def _requires_external_readback(self, node):
        if not node.side_effecting:
            return False
        if (node.capability in self._readback_required
                or (self.probe_refs and self.probe_refs.adapters_for(node.capability))):
            return True
        spec = self.registry.get(node.capability) if callable(getattr(self.registry, "get", None)) else None
        if getattr(spec, "isolation_class", "") not in ("external-provider", "social-provider"):
            return False
        # Only the co-located governed MCP bridge performs its own pinned,
        # journal-backed independent verification. A remote name is insufficient.
        from .operator_sdk import LocalOperatorClient
        client = getattr(self.executor, "client", None)
        if isinstance(client, LocalOperatorClient) and self._secure_executor_for is None:
            op = client._ops.get(node.operator)
            handler = getattr(op, "_handlers", {}).get(node.capability)
            from ..governed_mcp.operator import is_bridge_handler
            if is_bridge_handler(handler, node.capability):
                return False
        return True

    def _protected_dispatch(self, m, node):
        ent = self._lease_of(m, node.id)
        meta = (self.authority.lease(ent[0]) or {}).get("meta", {}) if ent else {}
        return meta.get("readback_required") or self._requires_external_readback(node)

    def _commit_readback(self, m, node, result, *, evidence=None, fork_deadline=None):
        """Win settlement before publishing a verified result. A concurrent resolver can already own it."""
        if not evidence and not self._protected_dispatch(m, node):
            return True
        from .approval import canonical
        from .authority import provider_ref_of
        from .ownership import FencedEventStore
        ent = self._lease_of(m, node.id)
        if not ent:
            return False
        lid = ent[0]
        lease = self.authority.lease(lid) or {}
        meta = lease.get("meta", {})
        proof = evidence or meta
        if (lease.get("state") != "dispatched" or not proof.get("readback_evidence")
                or proof.get("readback_sha256") != _hashlib.sha256(canonical(result)).hexdigest()):
            return False
        held = None
        if isinstance(self.store, FencedEventStore):
            leases = self.store._leases
            if self.store._strict or leases.is_managed(m.id):
                held = leases.held.get(m.id)
                if held is None:
                    return False
        ref = provider_ref_of(result)
        digest = _hashlib.sha256(canonical(dict(lease_id=lid, executed=True, result=result,
                                                provider_ref=ref))).hexdigest()
        return self.authority.resolve_dispatch(
            (lid, str(m.id), node.id, node.capability, m.tenant), True,
            dict(resolution_digest=digest, provider_ref=ref, action_sha256=meta["action_sha256"],
                 settled_at=time.time(), **(evidence or {})), mission_lease=held, fork_deadline=fork_deadline)

    def _held_readback_valid(self, m, node, attempt, check):
        from .approval import canonical
        lid = f"{m.id}:{node.id}:a{attempt}"
        lease = (self.authority.lease(lid) or {}) if self.authority else {}
        meta = lease.get("meta") or {}
        if not (check.get("readback_required") or meta.get("readback_required")):
            return not self._requires_external_readback(node)
        from .authority import provider_ref_of
        digest = _hashlib.sha256(canonical(dict(lease_id=lid, executed=True, result=check["result"],
                                                provider_ref=provider_ref_of(check["result"])))).hexdigest()
        return (lease.get("state") == "settled" and meta.get("resolution_digest") == digest
                and meta.get("tenant") == m.tenant
                and meta.get("capability") == node.capability and bool(meta.get("readback_evidence"))
                and meta.get("readback_sha256") == _hashlib.sha256(canonical(check["result"])).hexdigest())

    def _confirm_external_write(self, m, node, result, *, evidence=None) -> bool:
        """Only a qualified, bound lookup can confirm a probe-backed write. No negative here authorizes retry."""
        if not node.side_effecting:
            return True
        from .approval import canonical
        from .authority import Action, Verdict, provider_ref_of
        from .probes import ProbeContext, ProbeOutcome
        from .verify import proves_execution
        try:
            registry = getattr(self, "probe_refs", None)
            adapters = registry.adapters_for(node.capability) if registry else []
            ent = self._lease_of(m, node.id)
            lease = self.authority.lease(ent[0]) if ent else None
            meta = (lease or {}).get("meta") or {}
            if not adapters and not meta.get("readback_required"):
                return not self._requires_external_readback(node)
            if not (adapters and ent and lease and m.tenant and meta.get("action_sha256")
                    and meta.get("readback_required") and proves_execution(result)):
                return False
            lid, _, envelope_digest, attempt = ent
            ref = meta.get("effect_ref") or {}
            dispatched = meta["dispatched_at"]
            expected = dict(mission_id=str(m.id), tenant=m.tenant, node_id=node.id, capability=node.capability,
                            attempt=attempt, action_sha256=meta["action_sha256"])
            if (lease["state"] != "dispatched" or lid != f"{m.id}:{node.id}:a{attempt}"
                    or any(meta.get(k) != v for k, v in expected.items())
                    or not 0 < dispatched <= time.time() or not (ref or meta.get("idempotency_key"))):
                return False
            expected.update(lease_id=lid, effect_ref=ref)

            def authorized():
                if self._grant_refusal(m, node) is not None:
                    return False
                decision = self.authority.check(self._authority_key(m), m.tenant, Action(
                    capability=node.capability, arguments=dict(ref), risk_tier=1, side_effecting=True))
                return decision.verdict is Verdict.ALLOW and decision.envelope_digest == envelope_digest

            evidence_refs = []
            for qualification, probe in adapters:
                if not qualification.supports_lookup or not authorized():
                    return False
                ctx = ProbeContext(copy.deepcopy(lease), 1, time.time(), dispatched, dict(ref))
                read = probe(ctx)
                verdict = registry.judge(qualification, read, dispatched_at=dispatched, now=time.time())
                if verdict.outcome is not ProbeOutcome.CONFIRMED_EXECUTED:
                    return False
                observation = read.evidence or {}
                if (any(k not in observation or canonical(observation[k]) != canonical(v) for k, v in expected.items())
                        or not isinstance(read.result, dict) or canonical(read.result) != canonical(result)
                        or not read.provider_ref or read.provider_ref != provider_ref_of(result)
                        or observation.get("provider_ref", read.provider_ref) != read.provider_ref):
                    return False
                evidence_refs.append(observation["reference"])
            if not authorized():
                return False
            fields = dict(readback_evidence=evidence_refs,
                          readback_sha256=_hashlib.sha256(canonical(result)).hexdigest())
            if evidence is not None:
                # Fork drivers defer all ledger changes until their generation is fenced.
                evidence.update(fields)
                return True
            return self.authority.annotate_if(lid, ("dispatched",), ("resolution_digest",), **fields)
        except Exception:
            # A missing adapter, unavailable ledger or malformed observation cannot establish an outcome.
            return False

    def _lease_note(self, m: Mission, node_id: str, result: Any) -> None:
        """Keep the provider's reference on the reservation as soon as it is known: evidence for reconciliation if the outcome
        is never recorded."""
        ent = self._lease_of(m, node_id)
        if ent:
            from .authority import provider_ref_of  # noqa: PLC0415
            ref = provider_ref_of(result)
            if ref:
                self.authority.annotate_if(ent[0], ("dispatched", "unknown", "settled"), ("resolution_digest",), provider_ref=ref)

    def _lease_settle(self, m: Mission, node_id: str, result: Any = None) -> None:
        ent = self._lease_of(m, node_id)
        if ent:
            from .authority import provider_ref_of  # noqa: PLC0415
            self.authority.annotate_if(ent[0], ("dispatched", "unknown", "settled"), ("resolution_digest",), provider_ref=provider_ref_of(result) or None, settled_at=time.time())
        if ent and self.authority.settle(ent[0]):
            self._leases().pop((str(m.id), node_id), None)

    def _lease_failed(self, m: Mission, node_id: str, *, ran: bool, executed: bool | None = None) -> None:
        """`ran` False: it never dispatched -> release. `executed` True: it ran (settle). False: it provably did
        not apply (reconcile -> return). None: ambiguous -> UNKNOWN for a side-effecting capability (kept counted
        until reconciled), a plain return for one with no external effect."""
        ent = self._lease_of(m, node_id)
        if not ent:
            return
        lid, side_effecting = ent[0], ent[1]
        g = self.authority
        if not ran:
            ok = g.release(lid)
        elif executed is True:
            ok = g.settle(lid)
        elif executed is False or not side_effecting:
            ok = g.reconcile(lid, executed=False)
        else:
            if not g.unknown(lid) and (g.lease(lid) or {}).get("state") == "settled":
                return                      # the operator settled it; the caller still treats the outcome as unrecorded
            self.store.append("AuthorityLeaseUnknown", m.id, {"node_id": node_id, "lease_id": lid})
            return
        if ok:
            self._leases().pop((str(m.id), node_id), None)

    def _refuse_redispatch(self, m: Mission, plan: ExecutionPlan, node) -> bool:
        """This node's reservation was already dispatched by an earlier attempt (a retry after a timeout, or a run resumed after a
        restart). The effect may exist. It is NOT sent again: that would turn uncertainty into permission to repeat a side effect.
        The mission is PARKED (not failed): the reservation stays counted until someone reconciles it with evidence, and then this
        same mission resumes (`reconcile_node`)."""
        ent = self._lease_of(m, node.id)
        self.store.append("RedispatchRefused", m.id, {"node_id": node.id, "capability": node.capability,
                                                      "lease_id": ent[0] if ent else ""})
        self._park_for_reconciliation(m, node, "already dispatched by an earlier attempt; the outcome is unknown")
        return False

    def _park_for_reconciliation(self, m: Mission, node, reason: str) -> None:
        """Durably park the mission at a node whose dispatched reservation has an unknown outcome. Records everything a resumed
        run needs (node, attempt, reservation, idempotency key) in the log; completed nodes are untouched."""
        ent = self._lease_of(m, node.id)
        self.store.append("ReconciliationRequired", m.id, {
            "node_id": node.id, "capability": node.capability, "operator": getattr(node, "operator", ""),
            "lease_id": ent[0] if ent else "", "attempt": ent[3] if ent and len(ent) > 3 else int(getattr(node, "attempts", 0) or 0),
            "idempotency_key": getattr(node, "idempotency_key", "") or "", "reason": reason[:300], "at": time.time()})
        self.lifecycle.dispatch(GateReached(mission_id=m.id, node_id=node.id, capability=node.capability))
        self._set_state(m, MissionState.WAITING_RECONCILIATION)

    def _reconciliation_blocked(self, graph, pending: list) -> set:
        """Node ids that cannot run while a node awaits reconciliation: that node and everything that (transitively) depends on it."""
        blocked = {p["node_id"] for p in pending}
        grew = bool(blocked)
        while grew:
            grew = False
            for n in graph.nodes:
                if n.id not in blocked and any(d in blocked for d in (n.depends_on or [])):
                    blocked.add(n.id)
                    grew = True
        return blocked

    def _independent_work(self, mission_id: str, plan: ExecutionPlan) -> bool:
        """Is there a ready node that does not depend on a node awaiting reconciliation? (Then the mission is not stuck.)"""
        blocked = self._reconciliation_blocked(plan.graph, self.repo.pending_reconciliation(mission_id))
        status = self.repo.node_status(mission_id)
        done = {nid for nid, st in status.items() if st in _TERMINAL}
        return any(n.id not in done and status.get(n.id) != NodeState.FAILED and n.id not in blocked
                   for n in self.scheduler.ready(plan.graph, done, running=set(), policy=self.policy))

    def _downstream_reads(self, plan: ExecutionPlan, key: str) -> bool:
        """Does any node read world fact `key`? (A reconciled node that others read must come with the provider's real result.)"""
        for n in plan.graph.nodes:
            for v in (n.inputs or {}).values():
                if isinstance(v, dict) and v.get("$from_world") == key:
                    return True
        return False

    def _resolve_dispatch(self, m, rec, executed, ev, actor, reason, result, claim, mission_lease, action_digest):
        from hashlib import sha256
        from .approval import canonical
        from .reconcile import ReconciliationConflict

        lid = rec["lease_id"]
        binding = (lid, str(m.id), rec["node_id"], rec["capability"], m.tenant)
        # A fresh claimant can repair a crash after COMMIT only for the same
        # independently verified result. Never replace the first evidence.
        digest = sha256(canonical(dict(lease_id=lid, executed=executed, result=result,
                                       provider_ref=ev.get("provider_ref")))).hexdigest()
        fields = dict(reconcile_status="resolved_manually", resolved_by=str(actor).strip(),
                      resolution_reason=str(reason).strip()[:500], evidence=ev, resolved_at=time.time(),
                      manual_outcome="executed" if executed else "not_executed",
                      provider_ref=ev.get("provider_ref") or None, resolution_digest=digest, action_sha256=action_digest)
        if claim:
            fields.update(claim_token=claim.token, claim_owner=claim.owner)
        if not self.authority.resolve_dispatch(binding, executed, fields, claim=claim, mission_lease=mission_lease):
            raise ReconciliationConflict("reservation conflict or expired reconciliation claim")

    def _verify_reconciliation(self, m, pending, executed, ev, result, reason, principal, probed):
        """Under the mission lock, require independent confirmation before either ledger can move."""
        from .reconcile import verified_result
        if probed:
            return result
        lid = pending["lease_id"]
        meta = self.authority.lease(lid)["meta"]
        return verified_result(self._evidence_verifier, meta, lid, executed, ev, result)

    def reconcile_node(self, mission_id: str, node_id: str, *, executed: bool, evidence: dict, actor: str = "", reason: str,
                       result: "dict | None" = None, resume: bool = True, principal=None, expected_lease_id: str | None = None,
                       claim=None) -> Mission:
        """Resolve a node parked in WAITING_RECONCILIATION with evidence, and resume THIS mission.

        `executed=False`: the provider shows the effect did not happen. The reservation is released and the node runs again under a
        fresh reservation. `executed=True`: it did happen. The reservation is settled and the node is marked done from the evidence
        (no handler call); give the provider's real `result` when a later step reads what this node produced.

        Safety: everything is validated before anything changes; the ledger's atomic transition decides (the first resolver wins, a
        conflicting second one gets `ReconciliationConflict`); the whole operation holds the mission's run lock, so a concurrent run or
        a second reconciliation cannot dispatch the node twice; repeating the same decision is idempotent. Completed nodes are never
        rerun. `resume=False` leaves the mission PAUSED for the owner to resume. So does a mission rebuilt from the log that has no
        current resume authorization: the resolution is recorded and nothing is dispatched (it keeps waiting while another step is
        unresolved); ``grant_resume`` and ``run`` continue it."""
        from .reconcile import ReconciliationConflict, ReconciliationError, validate_evidence  # noqa: PLC0415
        if type(executed) is not bool:
            raise ReconciliationError("a definite execution verdict is required")
        ev = validate_evidence(evidence)
        ident = self._operator_identity(mission_id, principal, actor, "reconcile")
        actor = ident.get("approver", "")
        if not str(actor).strip():
            raise ReconciliationError("the person reconciling must be named")
        if len(str(reason).strip()) < 8:
            raise ReconciliationError("a reason of at least a few words is required")
        if self.authority is None:
            raise ReconciliationError("no authority ledger is configured, so nothing is reserved to reconcile")
        terminal = (MissionState.SUCCEEDED, MissionState.FAILED, MissionState.CANCELLED, MissionState.COMPENSATION_FAILED)
        with self._run_lock(mission_id):
            m = self._missions[mission_id]
            plan = self._plans[mission_id]
            self._require_log_integrity(mission_id, "reconciling a step")        # before the ledger moves
            from .principal import SYSTEM_PROBE_METHOD
            pending = next((r for r in self.repo.pending_reconciliation(mission_id) if r["node_id"] == node_id), None)
            if expected_lease_id is not None and (not pending or pending.get("lease_id") != expected_lease_id):
                raise ReconciliationConflict("probe no longer matches the pending dispatch")
            automated = (ident.get("principal") or {}).get("method") == SYSTEM_PROBE_METHOD
            from .ownership import FencedEventStore
            lease = claim.mission_lease if claim else None
            if isinstance(self.store, FencedEventStore):
                leases = self.store._leases
                if self.store._strict or leases.is_managed(m.id):
                    held = leases.held.get(m.id)
                    if held is None or (lease and lease is not held):
                        raise ReconciliationConflict("mission ownership changed during reconciliation")
                    lease = held
            mission_lease = lease
            action_digest = None
            if pending:
                lid = pending.get("lease_id") or ""
                meta = (self.authority.lease(lid) or {}).get("meta") or {}
                digest = meta.get("action_sha256")
                capability = pending.get("capability")
                if (not digest or not m.tenant or not capability
                        or lid != f"{m.id}:{pending['node_id']}:a{pending['attempt']}"
                        or meta.get("tenant") != m.tenant or meta.get("mission_id") != str(m.id)
                        or any(meta.get(k) != pending.get(k) for k in ("node_id", "capability", "attempt", "operator"))):
                    raise ReconciliationError("independent evidence binding does not match this dispatch")
                if not executed and (result is not None or ev.get("provider_ref") or meta.get("provider_ref")):
                    raise ReconciliationError("negative verdict contradicts provider evidence")
                action_digest = digest
                bound = dict(lease_id=lid, mission_id=str(m.id), node_id=node_id, capability=capability,
                             tenant=m.tenant, attempt=pending["attempt"], action_sha256=digest)
                if any(k in evidence and evidence[k] != value for k, value in bound.items()):
                    raise ReconciliationError("evidence contradicts the pending dispatch")
                result = self._verify_reconciliation(m, pending, executed, ev, result, reason, principal,
                                                     bool(automated and expected_lease_id and claim is not None))
            if ":fork:" in node_id and self.forks.owns(mission_id, node_id):
                # a fork branch is reconciled under the same contract; the fork controller applies it to the branch and resumes the fork
                return self.forks.reconcile_branch(m, mission_id, node_id, executed=executed, evidence=ev, actor=actor,
                                                   reason=reason, result=result, resume=resume, ident=ident, claim=claim,
                                                   mission_lease=mission_lease, action_digest=action_digest)
            pend = {p["node_id"]: p for p in self.repo.pending_reconciliation(mission_id)}
            rec = pend.get(node_id)
            if rec is None:
                prior = self.repo.last_reconciliation(mission_id, node_id)
                if prior is None:
                    raise ReconciliationError("this node has no unresolved reconciliation")
                if bool(prior.get("executed")) != bool(executed):
                    raise ReconciliationConflict(f"this node was already reconciled as "
                                                 f"{'executed' if prior.get('executed') else 'not executed'} by {prior.get('actor')}")
                if (resume and m.state not in terminal and not self.repo.pending_reconciliation(mission_id)
                        and self._may_dispatch(mission_id)):
                    return self._run_locked(mission_id)          # the same decision again: converge, never re-decide
                return m
            node = next((n for n in plan.graph.nodes if n.id == node_id), None)
            if node is None:
                raise ReconciliationError("unknown node")
            self._refuse_automatic_retry(mission_id, node, executed, ident, rec)
            if executed and node.produces and self._downstream_reads(plan, node.produces) and not result:
                raise ReconciliationError(f"later steps read '{node.produces}', which this node produces: supply the provider's "
                                          "real result so they run on facts, not on a placeholder")
            lid = rec.get("lease_id") or ""
            lease = self.authority.lease(lid) if lid else None
            if lease is None:
                raise ReconciliationError("the reservation behind this node is not in the authority ledger; resolve it there first")
            self._resolve_dispatch(m, rec, executed, ev, actor, reason, result, claim, mission_lease, action_digest)
            provider_ref = ev.get("provider_ref", "")
            if executed and self.repo.node_status(mission_id).get(node_id) != NodeState.DONE:
                self._complete_from_reconciliation(m, plan, node, ev, str(actor).strip(), result)
            self.store.append("ReconciliationResolved", mission_id, {
                "node_id": node_id, "lease_id": lid, "executed": bool(executed), "actor": str(actor).strip(),
                **{k: v for k, v in ident.items() if k != "approver"},
                "reason": str(reason).strip()[:500], "evidence": ev, "provider_ref": provider_ref, "at": time.time()})
            self._leases().pop((str(m.id), node_id), None)
            if m.state in terminal:
                return m                                         # the ledger and the record are settled; nothing to resume
            if not resume:
                self._set_state(m, MissionState.PAUSED)
                return m
            if not self._may_dispatch(mission_id):
                parked = MissionState.WAITING_RECONCILIATION if self.repo.pending_reconciliation(mission_id) else MissionState.PAUSED
                if m.state is not parked:
                    self._set_state(m, parked)
                return m
            return self._run_locked(mission_id)

    def _refuse_automatic_retry(self, mission_id: str, node, executed: bool, ident: dict, rec: dict) -> None:
        """"It did not happen" releases the reservation and lets the step be sent AGAIN. When the caller is the reconciliation supervisor (a service
        principal issued ``system-probe``: it acts on a probe, not on a person's word), that is an AUTOMATIC retry, which is prohibited unless the
        capability declares provider-enforced idempotency: absence in a lookup is evidence, not proof (a provider can still process a request it
        received), and nothing else prevents a second effect. The step then stays UNCERTAIN: recorded, the reservation untouched, the mission parked,
        and only an authenticated operator action (this same call with a person's principal) can send it again."""
        from .principal import SYSTEM_PROBE_METHOD  # noqa: PLC0415
        from .reconcile import ReconciliationError  # noqa: PLC0415
        from .types import automatic_retry_allowed  # noqa: PLC0415
        if executed or not node.side_effecting:
            return
        if (ident.get("principal") or {}).get("method") != SYSTEM_PROBE_METHOD:
            return                                              # a person's decision: authenticated, recorded, theirs
        spec = self.registry.get(node.capability)
        declared = getattr(spec, "idempotency", "") or ""
        if automatic_retry_allowed(declared):
            return
        self.store.append("AutomaticRetryRefused", mission_id, {
            "node_id": node.id, "capability": node.capability, "idempotency": declared or "none", "actor": str(ident.get("approver", "")),
            "lease_id": rec.get("lease_id", ""), "uncertain": True,
            "why": "the capability does not declare provider-enforced idempotency, so nothing prevents a second effect",
            "next": "an authenticated operator reconciles this node (reconcile_node with a person's principal)", "at": time.time()})
        raise ReconciliationError(f"{node.capability}: not re-dispatched automatically: the capability does not declare provider-enforced idempotency "
                                  f"(declared: {declared or 'none'}); the step stays uncertain and needs an authenticated operator")

    def _complete_from_reconciliation(self, m: Mission, plan: ExecutionPlan, node, ev: dict, actor: str, result) -> None:
        """Mark a node done from evidence that it executed. It becomes the same durable fact `_finish` records (a NodeSucceeded and
        the world observation), so a restart and every later step see it as completed work. Marked `reconciled` with who and why."""
        out = {**(dict(result) if isinstance(result, dict) else {}), "reconciled": True, "reconciled_by": actor, "evidence": ev}
        node.result, node.status = out, NodeState.DONE
        if node.produces:
            self._world(m.id).observe(node.produces, out, source="reconciliation", confidence=1.0)
        self.store.append("NodeSucceeded", m.id, {"node_id": node.id, "capability": node.capability, "result": out,
                                                  "reconciled": True})
        self._meter(m, node, "ok")

    def _superseded(self, m: Mission, node, e=None) -> "dict | None":
        """Is the executor now answering for this node SUPERSEDED, i.e. no longer the one that owns the step? True (a dict naming the
        reservation and why) when the executor itself says so (``stale_generation``, e.g. :class:`StaleExecution`), or when the reservation
        THIS dispatch used was settled/released by someone else in the meantime (another executor took the step over and the ledger moved
        on). An UNKNOWN reservation is not superseded: that is the ordinary "outcome unknown" park."""
        held = self._dispatched_leases().get((str(m.id), node.id), "")
        state, resolved_by = "", ""
        if held and self.authority is not None:
            rec = self.authority.lease(held)
            state = rec["state"] if rec else "gone"
            resolved_by = str(((rec or {}).get("meta") or {}).get("reconcile_status") or "")
        if e is not None and getattr(e, "stale_generation", False) is True:
            return {"lease_id": held, "lease_state": state, "why": "the executor reported that its claim was superseded"}
        # A reservation is settled/released by the executor itself in the normal course (the operator settles its own authorization), so the
        # state alone says nothing. It is a takeover when RECONCILIATION resolved it (reconcile_node, the probe supervisor: they record
        # `reconcile_status` on the reservation) or when the record is gone.
        if state == "gone" or (state in ("settled", "released") and resolved_by):
            return {"lease_id": held, "lease_state": state, "why": f"its reservation was already {state}"
                    + (f" by reconciliation ({resolved_by})" if resolved_by else "") + ": another executor took the step over"}
        return None

    def _park_stale(self, m: Mission, node, kind: str, detail: str, stale: dict) -> bool:
        """A superseded executor's answer (``kind`` = failure | result) is EVIDENCE of a possible duplicate effect, not an outcome: record it,
        keep the step UNCERTAIN and park the mission for an operator. NO NodeFailed, NO saga (compensating work another executor completed
        because this one was late would be wrong), NO commit of the result and NO automatic retry.

        The decision is made from the LOG's state of the mission, not from this driver's in-memory view (another driver may have finished the
        mission meanwhile). A mission the log already shows FAILED, CANCELLED or COMPENSATION_FAILED stays as it is: the answer is recorded as
        evidence only (``terminal``), the step is UNCERTAIN with a ``possible_duplicate`` residual (``classify_steps``), and nothing is parked,
        re-opened, retried, committed or compensated: a later ``reconcile_node`` has nothing pending to resume. A SUCCEEDED mission is parked for
        an operator as before; a mission that is still running is parked as before."""
        logged = self.repo.state(m.id)
        if logged in (MissionState.FAILED, MissionState.CANCELLED, MissionState.COMPENSATION_FAILED):
            self.store.append("StaleResultRecorded", m.id, {
                "node_id": node.id, "capability": node.capability, "kind": kind, "detail": detail[:300], "lease_id": stale["lease_id"],
                "lease_state": stale["lease_state"], "why": stale["why"], "terminal": True, "mission_state": logged.value,
                "action": f"the mission is already {logged.value} in the log: evidence only; the mission is not re-opened, nothing is retried, committed or compensated; "
                          "a possible duplicate effect is listed as a residual of the step", "at": time.time()})
            self._meter(m, node, "error")
            m.state = logged                                    # this driver's view follows the log; no event, so nothing is written over the terminal state
            return False
        self.store.append("StaleResultRecorded", m.id, {
            "node_id": node.id, "capability": node.capability, "kind": kind, "detail": detail[:300], "lease_id": stale["lease_id"],
            "lease_state": stale["lease_state"], "why": stale["why"],
            "action": "parked for operator reconciliation; nothing retried, nothing committed, nothing compensated", "at": time.time()})
        self._meter(m, node, "error")
        self._park_for_reconciliation(m, node, "stale: a superseded executor's answer arrived; a duplicate effect is possible")
        return False

    def _unknown_lease(self, m: Mission, node, error: "BaseException | None" = None) -> str:
        """The reservation id if this node's call may have executed, else '': UNKNOWN, or, for a side effect, already settled
        by an operator that shares the ledger although the runtime received no result (unless the error itself says nothing
        was applied)."""
        ent = self._lease_of(m, node.id)
        if not ent or self.authority is None:
            return ""
        rec = self.authority.lease(ent[0])
        settled_counts = node.side_effecting and not getattr(error, "not_applied", False)
        held = ("unknown", "settled") if settled_counts else ("unknown",)
        return ent[0] if rec and rec["state"] in held else ""

    def _release_undispatched(self, m: Mission) -> None:
        """A mission ended or was cancelled: reservations that never dispatched go back. Dispatched ones stay."""
        if self.authority is None:
            return
        for (mid, nid), ent in list(self._leases().items()):
            if mid == str(m.id) and self.authority.release(ent[0]):
                self._leases().pop((mid, nid), None)

    # ── hard limits: money, tokens and time are ceilings the serial loop enforces, not numbers it records ──────────
    def _segments(self) -> dict:
        return self.__dict__.setdefault("_run_segments", {})

    def _hard_limit(self, m: Mission, graph, status: dict, about_to_run) -> "dict | None":
        """The first hard ceiling this mission has reached or would pass by dispatching `about_to_run`, else None.
        `deadline` is absolute; `wall_clock_s` counts the ACTIVE run time of this driver segment (a mission parked for
        a human is not running); `usd`/`tokens` count executed nodes plus the wave about to start."""
        now = time.time()
        if m.deadline is not None and now >= float(m.deadline):
            return {"limit": "deadline", "used": round(now, 3), "cap": float(m.deadline)}
        start = self._segments().get(str(m.id))
        cap_s = float(getattr(m.budget, "wall_clock_s", 0) or 0)
        if start is not None and cap_s > 0 and time.monotonic() - start >= cap_s:
            return {"limit": "wall_clock_s", "used": round(time.monotonic() - start, 3), "cap": cap_s}
        if not about_to_run:
            return None
        done = [n for n in graph.nodes if status.get(n.id) == NodeState.DONE]
        usd = sum(float(getattr(n.cost, "usd", 0.0) or 0.0) for n in done) + \
            sum(float(getattr(n.cost, "usd", 0.0) or 0.0) for n in about_to_run)
        if m.budget.usd and not (usd <= float(m.budget.usd) + 1e-9):     # `not <=` also refuses NaN
            return {"limit": "usd", "used": round(usd, 6), "cap": float(m.budget.usd)}
        tokens = sum(int(getattr(n.cost, "tokens", 0) or 0) for n in done) + \
            sum(int(getattr(n.cost, "tokens", 0) or 0) for n in about_to_run)
        if m.budget.tokens and tokens > int(m.budget.tokens):
            return {"limit": "tokens", "used": tokens, "cap": int(m.budget.tokens)}
        return None

    def _block_hard_limit(self, m: Mission, limit: dict) -> None:
        """A ceiling was reached. The mission stops (nothing further is dispatched) with a reason an owner or a supervisor
        can act on; extending the budget and starting a continuation is the owner's decision, not a silent retry."""
        self.store.append("HardLimitReached", m.id, dict(limit))
        m.outcome = {"blocked": "hard_limit", **limit}
        self.lifecycle.dispatch(GateReached(mission_id=m.id, node_id="", capability=""))
        self._set_state(m, MissionState.FAILED)

    def _block_authority(self, m: Mission, node, res) -> None:
        """Production: the envelope forbids this action. Like a policy DENY it is a hard stop with an actionable reason."""
        status = self.repo.node_status(m.id)
        left = [n.capability for n in self._plans[m.id].graph.nodes if n.side_effecting and status.get(n.id) == NodeState.DONE]
        m.outcome = {"blocked": "authority_denied", "node": node.id, "capability": node.capability,
                     "rule": res.rule if res else "no_authority", "reason": res.reason if res else "",
                     "amendment": res.amendment if res else None,
                     # what this refusal leaves in place, and that nothing was undone: undoing it is a separate, authorized action (compensate())
                     "effects_remaining": left, "compensation": "none performed: undoing completed steps is a separate, explicitly authorized action"}
        self.lifecycle.dispatch(GateReached(mission_id=m.id, node_id=node.id, capability=node.capability))
        self._set_state(m, MissionState.FAILED)

    def _pre_exec_ok(self, m: Mission, plan: ExecutionPlan, node) -> bool:
        """Node-admission seam, evaluated BEFORE dispatch (no operator has run, nothing to compensate).

        The open-core default admits every node (``return True``), so the kernel's behaviour is unchanged.
        An overlay (the enterprise runtime) overrides this to enforce deny-by-default gates at the syscall
        boundary — identity/authz, resource-tenancy, metering budget — and, when it refuses a node, to record
        its own governance event(s) and call ``self._fail(m, plan, reason=...)`` before returning False, so a
        denied node fails the mission fail-closed. It runs ahead of ``_resolve_inputs`` in BOTH the serial and
        concurrent paths, so a refusal costs no network and no partial side effect."""
        return True

    def _inputs_unavailable(self, m: Mission, plan: ExecutionPlan, node) -> bool:
        """True (and the mission is failed with a clear reason) when the selected capability's node would run
        without the scope its decision supplied: the mission was rehydrated from a ledger that records only an
        inputs digest and the caller did not re-supply the values. Never run with partial scope."""
        if m.inputs_unavailable and node.capability == m.selected_capability:
            reason = (f"inputs_unavailable: {node.capability} needs the decision inputs "
                      "(not stored in the ledger); rehydrate(mission_id, inputs=...)")
            self.store.append("NodeFailed", m.id, {"node_id": node.id, "capability": node.capability,
                                                   "reason": "inputs_unavailable", "error": reason})
            self._fail(m, plan, reason=reason)
            return True
        return False

    def _meter(self, m: Mission, node, outcome: str) -> None:
        """Per-node usage seam, called once for every node that reached dispatch — ``outcome`` is ``"ok"`` on
        a committed result and ``"error"`` on a failed one. The open-core default is a no-op; an overlay
        overrides it to record a tenant-scoped usage/metering event. Placed so the serial and concurrent
        paths meter identically."""

    def _execute(self, m: Mission, plan: ExecutionPlan, world: WorldState, node) -> bool:
        """Serial node execution (the ``max_concurrency == 1`` route) — admit, resolve inputs, invoke the
        operator, apply the result. Behaviour is byte-identical to the historical path (``_pre_exec_ok``
        admits every node by default)."""
        if self._inputs_unavailable(m, plan, node):
            return False
        if not self._pre_exec_ok(m, plan, node):
            return False
        inputs = self._resolve_inputs(m, world, node)
        approved = self._is_approved(m, node)
        if not self._check_approval_dispatch(m, node, inputs, approved):
            return False
        refused = self._execution_refusal(m, node, inputs, approved=approved)   # current authority, at the moment of dispatch
        if refused is not None:
            self._block_authority(m, node, refused)
            return False
        self._require_log_integrity(m.id, f"dispatching {node.capability}")     # BEFORE the reservation is taken and the dispatch recorded
        status, res = self._dispatch_reservation(m, node, inputs, approved)
        if status == "refused":
            return self._refuse_dispatch(m, plan, node, res, approved)
        inputs = self._claim_dispatch(m, plan, node, inputs, status, approved)
        if inputs is None:
            return False
        try:
            result = self._executor_for(m).run(node, inputs)
        except Exception as e:  # noqa: BLE001
            return self._fail_node(m, plan, world, node, e)
        return self._finish(m, plan, world, node, result)

    def _fail_node(self, m: Mission, plan: ExecutionPlan, world: WorldState, node, e) -> bool:
        """The operator raised — record, learn, compensate, fail. Shared by the serial and concurrent
        paths so failure semantics are identical.

        An answer from an executor that has been SUPERSEDED (see ``_superseded``) is not this step's failure: it is recorded as stale
        evidence and the mission is parked for an operator, with no saga, no retry and no failure."""
        stale = self._superseded(m, node, e)
        if stale is not None:
            return self._park_stale(m, node, "failure", f"{type(e).__name__}: {str(e)[:200]}", stale)
        protected = self._protected_dispatch(m, node)
        self._lease_failed(m, node.id, ran=True, executed=False if not protected and getattr(e, "not_applied", False) else None)
        if protected or self._unknown_lease(m, node, e):
            # The call may have been sent, so this is neither a failure nor safe to repeat. Park the mission; do not compensate
            # earlier steps or declare failure on a guess. `reconcile_node` decides, with evidence, and resumes this mission.
            self._meter(m, node, "error")
            self._park_for_reconciliation(m, node, f"{type(e).__name__}: {str(e)[:200]}; the outcome is unknown")
            return False
        self.store.append("NodeFailed", m.id,
                          {"node_id": node.id, "capability": node.capability, "error": str(e)})
        self._meter(m, node, "error")
        self.learning.record_capability(node.capability, False)
        self._observe_routing(node, False)
        self._saga(m, plan, world)
        self._fail(m, plan, reason=f"{node.capability}: {e}")
        return False

    def _finish(self, m: Mission, plan: ExecutionPlan, world: WorldState, node, result, *, reviewed=False) -> bool:
        """Apply a successful operator result: verify before it becomes authoritative, commit to world
        state, emit the success event. This mutates shared world/learning state, so the concurrent path
        calls it SERIALLY in deterministic node order after the parallel operator invocations have joined
        — the network wait overlaps, the state transition does not.

        A result from an executor that has been SUPERSEDED (``_superseded``) is not committed: it is stale evidence (see ``_fail_node``)."""
        stale = self._superseded(m, node)
        if stale is not None:
            return self._park_stale(m, node, "result", f"a result arrived after the step was taken over: {str(result)[:200]}", stale)
        if not reviewed and not self._confirm_external_write(m, node, result):
            self._lease_failed(m, node.id, ran=True, executed=None)
            self._park_for_reconciliation(m, node, "independent provider read-back did not confirm the write")
            return False
        node.result = result
        # A capability that ran WITHOUT a runtime approval and answered "staged / awaiting approval" did NOT
        # execute: it must not be committed as a success (the hole where an ungated node's
        # ``pending_approval()`` preview was minted into world state). The ungoverned HTTP path still returns
        # that dict to its caller unchanged — only mission verification treats it as not-committed. The node
        # fails closed (``staged_not_executed``) rather than re-parking: the planner/policy chose NOT to gate
        # it, so there is no human task to resume, and failing keeps the gated flows (which park BEFORE
        # dispatch and then run with ``_approval``) untouched.
        if is_staged(result) and self._approval_marker(m.id, node.id) is None:
            self._lease_failed(m, node.id, ran=True, executed=False)     # a staged preview did not execute
            self.store.append("NodeFailed", m.id,
                              {"node_id": node.id, "capability": node.capability,
                               "reason": "staged_not_executed",
                               "error": f"{node.capability} returned a staged result "
                                        f"({result.get('status')}) without a runtime approval; not executed"})
            self._meter(m, node, "error")
            self.learning.record_capability(node.capability, False)
            self._observe_routing(node, False)
            self._saga(m, plan, world)
            self._fail(m, plan, reason=f"{node.capability}: staged_not_executed")
            return False
        # The reservation is settled only AFTER the outcome is in the log (every branch below). A stop in between leaves it
        # DISPATCHED, which parks the node for reconciliation, or, once the success is recorded, is settled from the log.
        self._lease_note(m, node.id, result)
        # A READ that reports its own failure is not a success. Verification below covers consequential nodes only, so without this a
        # read-only step answering {"status": "error", ...} was recorded as NodeSucceeded, its error dict became the world fact of its
        # outcome, and every later step ran on it (found 2026-11-24: a recommendation step "succeeded" with no audit to read). The same
        # shared classifier decides; the operator's own short error and summary are kept with the failure.
        if not needs_verification(node):
            failed, why = result_failed(result, side_effecting=False, declares_outputs=True)
            if failed:
                detail = {k: str(result.get(k))[:300] for k in ("error", "summary") if isinstance(result, dict) and result.get(k)}
                self.store.append("NodeFailed", m.id, {"node_id": node.id, "capability": node.capability, "reason": "operator_reported_failure",
                                                       "error": why, **({"operator": detail} if detail else {})})
                self._lease_settle(m, node.id, result)
                self._meter(m, node, "error")
                self.learning.record_capability(node.capability, False)
                self._observe_routing(node, False)
                self._saga(m, plan, world)
                self._fail(m, plan, reason=f"{node.capability}: {detail.get('error') or why}")
                return False
        # P7B: verify a consequential result BEFORE it becomes authoritative world state.
        if needs_verification(node) and node.id not in self._verify_ok(m.id):
            vr = self.verifier.verify(node, result, world, m)
            self.evidence.record_verification(m.id, node.id, vr)
            self.learning.record_verification(node.capability, vr.decision == VerificationDecision.ACCEPT)
            if not reviewed and not self._commit_readback(m, node, result):
                self._park_for_reconciliation(m, node, "independent settlement lost during verification")
                return False
            if vr.decision != VerificationDecision.ACCEPT:
                # The operator's own refusal (its error code and one-line summary, both short strings) is recorded with the failed verification,
                # so a reader of the log or the cockpit sees WHY (`plan_digest_mismatch`), not only that the outcome check failed.
                why = {k: str(result.get(k))[:300] for k in ("error", "summary") if isinstance(result, dict) and result.get(k)}
                # A side effect held for a person keeps its result, so accepting it commits what the one call returned.
                keep = node.side_effecting and vr.decision != VerificationDecision.REJECT
                ent = self._lease_of(m, node.id) if keep else None
                readback = ent and self.authority.lease(ent[0])["meta"].get("readback_required")
                self.store.append("VerificationFailed", m.id,
                                  {"node_id": node.id, "capability": node.capability,
                                   "decision": vr.decision.value, "checks": vr.checks, **({"operator": why} if why else {}),
                                   **({"readback_required": True} if readback else {}),
                                   **({"result": result} if keep else {})})
                self._lease_settle(m, node.id, result)              # it executed: counters now hold the confirmed consumption
                if vr.decision == VerificationDecision.REJECT:      # malformed / lost permission
                    self.learning.record_capability(node.capability, False)
                    self._observe_routing(node, False)
                    self._saga(m, plan, world)
                    self._fail(m, plan, reason=f"verification rejected {node.capability}")
                else:                                              # ESCALATE → a human decides
                    self._park_verification(m, node, vr)
                return False
        elif not reviewed and not self._commit_readback(m, node, result):
            self._park_for_reconciliation(m, node, "independent settlement lost before commit")
            return False
        node.status = NodeState.DONE
        if node.produces:
            world.observe(node.produces, result, source=node.operator, confidence=1.0)
        # an operator may also REPORT world facts it learned, each with its own source + confidence
        # (this is how conflicting / low-confidence beliefs enter — see _belief_issue below)
        for obs in (result.get("_observations") if isinstance(result, dict) else None) or []:
            if not isinstance(obs, dict) or not isinstance(obs.get("key"), str) or not obs["key"]:
                continue                                        # malformed report: ignore it, never fail the node
            try:
                conf = min(1.0, max(0.0, float(obs.get("confidence", 1.0))))
            except (TypeError, ValueError):
                continue
            world.observe(obs["key"], obs.get("value"), obs.get("source", node.operator),
                          conf,
                          source_type=obs.get("source_type", "prior"),
                          source_ref=obs.get("source_ref", ""))
        self.store.append("NodeSucceeded", m.id,
                          {"node_id": node.id, "capability": node.capability, "result": result})
        self._lease_settle(m, node.id, result)   # it executed and the log says so
        self._meter(m, node, "ok")              # one usage event per executed node (overlay hook; no-op by default)
        self.learning.record_capability(node.capability, True)
        self._observe_routing(node, True)
        return True

    def _observe_routing(self, node, ok: bool) -> None:
        """Routing learning (P9b): which provider serves an outcome best — shadow-only, never mutates
        production routing until a policy promotes it."""
        if node.produces:
            self.learners.routing.observe(node.produces, node.capability, ok)

    def _execute_wave(self, m: Mission, plan: ExecutionPlan, world: WorldState, nodes: list):
        """Run one ready wave. The nodes are independent (all deps already terminal), so their operator
        invocations may overlap. Returns True (all committed), False (a node failed/parked → mission
        stopped), or "parked" (a belief needs disambiguation before this wave runs).

        Concurrency is bounded by ``self.max_concurrency`` and per-operator limits (``policy
        .per_operator_limit``). max_concurrency==1 is the exact historical serial drain. Regardless of
        concurrency, results are COMMITTED serially in deterministic node order, so world state, events and
        the plan fingerprint are identical to a serial run — only the network waits overlap.
        """
        # Belief gate is a pre-execution check on independent inputs; park the mission if any node's input
        # is conflicting/uncertain (same as the serial path, evaluated up-front for the whole wave).
        for node in nodes:
            issue = self._belief_issue(node, world)
            if issue is not None:
                self._park_disambiguation(m, node, *issue)
                return "parked"

        if self.max_concurrency <= 1 or len(nodes) <= 1:
            parked = False
            for node in nodes:
                if m.state is MissionState.CANCELLED:        # cancelled while an earlier node ran: do not dispatch the next
                    return False
                if self._execute(m, plan, world, node) is False:
                    if m.state is MissionState.WAITING_RECONCILIATION:
                        parked = True                    # this node waits for reconciliation; the rest of the wave does not
                        continue
                    return False
            return not parked

        # Concurrent path: resolve inputs from the current (stable) world snapshot and emit the dispatch
        # events in node order, then invoke operators concurrently, then commit results in node order.
        import concurrent.futures as _cf
        # once for the wave, BEFORE the first reservation: refusing halfway would leave nodes holding reservations or marked sent that were not
        self._require_log_integrity(m.id, "dispatching a wave")
        # Every node is checked and holds its reservation before any is marked dispatched, so a refusal leaves none of the wave
        # recorded as sent when it was not.
        checked = []
        for node in nodes:
            if self._inputs_unavailable(m, plan, node):
                return False
            if not self._pre_exec_ok(m, plan, node):     # admit (fail-closed) before any dispatch, like serial
                return False
            inputs = self._resolve_inputs(m, world, node)
            approved = self._is_approved(m, node)
            if not self._check_approval_dispatch(m, node, inputs, approved):
                return False
            refused = self._execution_refusal(m, node, inputs, approved=approved)    # as in `_execute`
            if refused is not None:
                self._block_authority(m, node, refused)
                return False
            status, res = self._dispatch_reservation(m, node, inputs, approved)
            if status == "refused":
                return self._refuse_dispatch(m, plan, node, res, approved)
            checked.append((node, inputs, status, approved))
        prepared, parked = [], False
        for node, inputs, status, approved in checked:
            sent = self._claim_dispatch(m, plan, node, inputs, status, approved)
            if sent is None:
                if m.state not in (MissionState.WAITING_RECONCILIATION, MissionState.WAITING_HUMAN):
                    return False
                parked = True                           # this node waits; the rest of the wave is still sent and committed
                continue
            prepared.append((node, sent))
        if not prepared:
            return not parked
        sems = self._operator_semaphores([n.operator for n, _ in prepared])

        def _call(node, inputs):
            sem = sems.get(node.operator)
            if sem is None:
                return self._executor_for(m).run(node, inputs)
            with sem:                                    # honour per-operator in-flight limits
                return self._executor_for(m).run(node, inputs)

        results: dict[str, tuple[str, object]] = {}
        workers = min(self.max_concurrency, len(prepared))
        with _cf.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_call, node, inputs): node.id for node, inputs in prepared}
            for fut in _cf.as_completed(futs):           # JOIN BARRIER — all invocations complete here
                nid = futs[fut]
                try:
                    results[nid] = ("ok", fut.result())
                except Exception as e:  # noqa: BLE001
                    results[nid] = ("err", e)

        for node, _ in prepared:                         # commit serially, deterministic order
            kind, payload = results[node.id]
            ok = (self._fail_node(m, plan, world, node, payload) if kind == "err"
                  else self._finish(m, plan, world, node, payload))
            if ok is False:                              # first failure/park stops the mission (fail-fast)
                if m.state is MissionState.WAITING_RECONCILIATION and not parked:
                    parked = True                        # ... but results that already came back are committed, never discarded
                    continue
                return False
        return not parked

    def _operator_semaphores(self, operators) -> dict:
        """A bounding Semaphore per operator that declares a per_operator_limit — so a wave never issues
        more than the provider allows in flight, independent of the global concurrency cap."""
        import threading
        sems: dict[str, threading.Semaphore] = {}
        for op in set(operators):
            limit = self.policy.per_operator_limit.get(op)
            if limit:
                sems[op] = threading.Semaphore(limit)
        return sems

    def _resolve_inputs(self, m: Mission, world: WorldState, node) -> dict:
        resolved: dict[str, Any] = {"_goal": m.goal, "_mission": str(m.id)}
        for k, v in node.inputs.items():
            if k in _RESERVED_INPUT_KEYS:   # a node must never override runtime-reserved keys (token binding)
                import logging  # noqa: PLC0415
                logging.getLogger("agentic_os.runtime").warning(
                    "node %s tried to set reserved input %r; ignored", getattr(node, "id", "?"), k)
                continue
            if isinstance(v, dict) and "$from_world" in v:
                resolved[k] = copy.deepcopy(world.get(v["$from_world"]))
            else:
                resolved[k] = copy.deepcopy(v)
        # The approval signal delivered to a resumed handler as `_approval`: a truthy marker that a human
        # cleared THIS node — the handler's cue to EXECUTE the real side effect instead of re-staging it
        # (N3) — merged with any typed `edit` the approver supplied. Event-sourced (folded from
        # ApprovalGranted), so it survives replay. Absent on the ungoverned/pre-approval path, so a handler
        # invoked directly (e.g. /agent/run) still stages rather than acts.
        # Mission.inputs reach ONLY the node bound to the launcher-selected capability, never over explicit
        # node.inputs or runtime-reserved keys (approval keys were already stripped at mission creation).
        if m.selected_capability and node.capability == m.selected_capability:
            for k, v in (m.inputs or {}).items():
                if k in resolved or k in _RESERVED_INPUT_KEYS or is_approval_key(k):
                    continue
                resolved[k] = copy.deepcopy(strip_approval_keys(v))
        approval = self._approval_marker(m.id, node.id)
        if approval is not None:
            resolved["_approval"] = approval
            resolved["_node"] = node.id   # lets HTTPOperatorClient bind a signed approval token to this node
        return resolved

    def _approval_edit(self, mission_id: str, node_id: str) -> dict | None:
        """The human `edit` payload from the latest ApprovalGranted for this node (None if there was
        no approval, or it carried no edit)."""
        edit = None
        for e in self.store.for_mission(mission_id):
            if e.payload.get("node_id") == node_id and e.type in ("ApprovalGranted", "ApprovalInvalidated"):
                edit = e.payload.get("edit") if e.type == "ApprovalGranted" else None
        return edit

    def _approval_marker(self, mission_id: str, node_id: str) -> dict | None:
        """The `_approval` signal for a resumed node: a truthy marker that a human CLEARED this node,
        merged with any typed `edit` — so a gated handler executes the real side effect on approval (N3)
        rather than returning pending forever. ``None`` when the node was never approved."""
        granted = False
        edit = None
        approver = ""
        for e in self.store.for_mission(mission_id):
            if e.type == "ApprovalGranted" and e.payload.get("node_id") == node_id:
                granted = True
                approver = str(e.payload.get("approver") or "")
                edit = e.payload.get("edit")
            elif e.type == "ApprovalInvalidated" and e.payload.get("node_id") == node_id:
                granted, edit, approver = False, None, ""
        if not granted:
            return None
        marker: dict = {"approved": True}
        if isinstance(edit, dict):
            marker.update(copy.deepcopy(edit))
        elif edit is not None:
            marker["edit"] = edit
        return self._bind_identity(marker, mission_id, approver)

    def _bind_identity(self, marker: dict, mission_id: str, approver: str) -> dict:
        """Who approved and for which tenant come from the recorded decision and the mission, never from an edit."""
        marker.pop("by", None)
        marker.pop("tenant", None)
        if approver:
            marker["by"] = approver
        tenant = str(getattr(self._missions.get(mission_id), "tenant", "") or "")
        if tenant:
            marker["tenant"] = tenant
        return marker

    # ── human gates ────────────────────────────────────────────────────────────
    def _ceiling_hold(self, m: Mission, node, edit: "dict | None" = None, inputs: "dict | None" = None) -> "dict | None":
        """The envelope ceiling that would refuse this side-effecting step right now (read only, nothing reserved), else None.

        Only a step that holds no reservation is looked at (a parked step holds none): a reservation already taken is kept and
        dispatched by the runtime, and is not counted twice. Anything that cannot be read here is left to the dispatch path, which
        refuses on its own."""
        guard = self.authority
        if guard is None or not getattr(node, "side_effecting", False) or not m.tenant or self._lease_of(m, node.id) is not None:
            return None
        try:
            key = self._authority_key(m)
            if not key:
                return None
            action = self._action_for(m, node, self._world(m.id), inputs)
            if edit:
                changed = {k: v for k, v in edit.items() if not str(k).startswith("_") and not is_approval_key(k)}
                if changed:
                    action = replace(action, arguments={**action.arguments, **changed})
            return guard.full_ceiling(key, m.tenant, action)
        except Exception:  # noqa: BLE001 - the dispatch path decides; this only explains
            return None

    def _park(self, m: Mission, node, decision=None) -> None:
        node.status = NodeState.WAITING
        rules = decision.rules if decision else []
        why = f" [{', '.join(rules)}]" if rules else ""
        ceiling = self._ceiling_hold(m, node)
        task = HumanTask(
            mission_id=m.id, node_id=node.id,
            assignee=self._assignee(node),
            prompt=(f"Held: {ceiling_message(node.capability, ceiling)}{why}" if ceiling
                    else f"Approve '{node.capability}' ({node.operator})?{why}"),
            evidence=[f"capability={node.capability}", f"side_effecting={node.side_effecting}",
                      f"produces={node.produces}"],
        )
        world = self._world(m.id)
        summary = self._action_summary(m, world, node)
        if summary:
            task.evidence.append("action=" + ", ".join(f"{k}={v}" for k, v in summary.items()))
        self.store.append("NodeParked", m.id,
                          {"node_id": node.id, "capability": node.capability,
                           "inputs_sha256": self._node_inputs_digest(m, world, node),
                           "approval_scope": self._approval_scope(m, node, self._next_dispatch(m, node)),
                           "attempt": self._next_dispatch(m, node),
                           "action_summary": summary,
                           "rules": rules,
                           "risk": to_jsonable(decision.risk) if decision else {},
                           "approval_packet": decision.packet if decision else {},
                           **({"held_by_ceiling": ceiling} if ceiling else {}),
                           "human_task": {"id": task.id, "assignee": task.assignee,
                                          "prompt": task.prompt, "evidence": task.evidence,
                                          "options": task.options}})
        self.lifecycle.dispatch(GateReached(mission_id=m.id, node_id=node.id, capability=node.capability))
        self._set_state(m, MissionState.WAITING_HUMAN)

    def _block_denied(self, m, node, decision) -> None:
        """mission-policy/v1 — a DENY rule forbids this action outright. Unlike a gate, no human can
        approve it; the mission blocks with the policy's actionable reason (deny always wins)."""
        self.store.append("PolicyDenied", m.id,
                          {"node_id": node.id, "capability": node.capability,
                           "policy": decision.policy_ref, "policy_digest": decision.policy_digest,
                           "explain": decision.explain})
        m.outcome = {"blocked": "policy_denied", "node": node.id, "capability": node.capability,
                     "policy": decision.policy_ref, "policy_digest": decision.policy_digest,
                     "message": decision.explain.get("message", "")}
        self.lifecycle.dispatch(GateReached(mission_id=m.id, node_id=node.id, capability=node.capability))
        self._set_state(m, MissionState.FAILED)

    # ── belief-driven disambiguation (state estimation, Whitepaper v5 · P4) ──────
    def _belief_issue(self, node, world: WorldState):
        """A required $from_world input whose fused belief is conflicting or low-confidence.
        Observations are not facts — surface the disagreement instead of silently trusting one.
        MATERIAL fields only: a field the node declares cosmetic never blocks execution, so
        disagreement on non-material metadata does not gate (spec §3)."""
        cosmetic = set(getattr(node, "cosmetic_inputs", []) or [])
        for v in node.inputs.values():
            if isinstance(v, dict) and "$from_world" in v:
                key = v["$from_world"]
                if key in cosmetic:
                    continue                      # non-material — disagreement here is not a gate
                b = self.context.resolve(ContextIntent(kind=RESOLVE_BELIEF, world=world, key=key)).value
                if b is not None and (b.conflict or b.confidence < self.disambiguation_confidence):
                    return key, b
        return None

    @staticmethod
    def _evidence_lines(key: str, belief) -> list:
        """What the controller is shown, one line per reader.

        A reader that lost is still evidence: "the regex read `crossing` from
        span 12-27 and the model read `persistent` from the whole sentence" is
        decidable, and "two sources disagreed" is not.
        """
        lines = [f"key={key}", f"current={belief.value!r}",
                 f"confidence={belief.confidence}", f"conflict={belief.conflict}"]
        for de in getattr(belief, "evidence", ()) or ():
            ref = f" @{de.source_ref}" if getattr(de, "source_ref", "") else ""
            lines.append(
                f"read by {de.source_type}{ref}: {de.value!r} "
                f"(confidence {de.confidence})")
        if not getattr(belief, "evidence", ()):
            # Older observations carry no per-reader evidence. Say so rather
            # than showing a shorter list that looks like agreement.
            lines.append(f"sources={belief.sources} "
                         "(no per-reader evidence recorded for this belief)")
        return lines

    def _park_disambiguation(self, m: Mission, node, key: str, belief) -> None:
        node.status = NodeState.WAITING
        why = "conflicting sources" if belief.conflict else f"low confidence ({belief.confidence})"
        # The per-reader packet, not a summary of it. The gate exists so a
        # person decides which reading is right; handing them
        # "sources=['a','b']" tells them a disagreement happened and withholds
        # the only thing they need to settle it — what each reader actually
        # read, and from where. `_evidence_lines` keeps the old key/current
        # lines so existing consumers of `HumanTask.evidence` still parse.
        task = HumanTask(
            mission_id=m.id, node_id=node.id, assignee="data-steward",
            prompt=f"Resolve '{key}' before '{node.capability}' runs — {why}.",
            evidence=self._evidence_lines(key, belief),
            options=["resolve"],
        )
        self.store.append("NodeParked", m.id,
                          {"node_id": node.id, "capability": node.capability,
                           "human_task": {"id": task.id, "kind": "disambiguation", "key": key,
                                          "assignee": task.assignee, "prompt": task.prompt,
                                          "evidence": task.evidence, "options": task.options}})
        self.store.append("BeliefDisputed", m.id,
                          {"key": key, "value": belief.value, "sources": belief.sources,
                           "confidence": belief.confidence, "conflict": belief.conflict,
                           # the per-reader evidence the controller weighs — survives replay
                           "evidence": [to_jsonable(de) for de in belief.evidence]})
        self._set_state(m, MissionState.WAITING_HUMAN)

    # ── verification escalation (P7B) ───────────────────────────────────────────
    def _park_verification(self, m: Mission, node, vr) -> None:
        node.status = NodeState.WAITING
        failed = [c for c in vr.checks if not c["passed"]]
        task = HumanTask(
            mission_id=m.id, node_id=node.id, assignee="verifier",
            prompt=f"Verify '{node.capability}' before its result is accepted — {len(failed)} check(s) failed.",
            evidence=[f"{c['stage']}: {c['detail']}" for c in failed] or ["assertion(s) unmet"],
            options=["accept", "reject"],
        )
        self.store.append("NodeParked", m.id,
                          {"node_id": node.id, "capability": node.capability,
                           "human_task": {"id": task.id, "kind": "verification",
                                          "assignee": task.assignee, "prompt": task.prompt,
                                          "evidence": task.evidence, "options": task.options}})
        self._set_state(m, MissionState.WAITING_HUMAN)

    def _verify_ok(self, mission_id: str) -> set:
        """Node ids a human has accepted despite a failed verification (re-run skips the gate)."""
        return {e.payload["node_id"] for e in self.store.for_mission(mission_id)
                if e.type == "VerificationOverridden"}

    def _parked_nodes(self, mission_id: str) -> set:
        """Node ids with an open human task (NodeParked minus NodeResumed/NodeSkipped)."""
        parked: set = set()
        for e in self.store.for_mission(mission_id):
            if e.type == "NodeParked":
                parked.add(e.payload["node_id"])
            elif e.type in ("NodeResumed", "NodeSkipped"):
                parked.discard(e.payload.get("node_id"))
        return parked

    # ── operator identity ──────────────────────────────────────────────────────
    def principal_verifier(self):
        return self._principal_verifier if self._principal_verifier is not None else default_issuer()

    def _operator_identity(self, mission_id: str, principal, actor: str, action: str) -> dict:
        """Who is acting, as a record for the log. With a principal: its proof is verified and its tenant must be the mission's (or
        the all-tenant admin); otherwise the action is refused and the refusal recorded. Without one, only an explicit test policy
        that allows anonymous operators lets it through, and the record says the actor was NOT authenticated."""
        m = self._missions.get(mission_id)

        def refuse(reason: str, exc, claimed: str = ""):
            self.store.append("PrincipalRefused", mission_id, {"action": action, "reason": reason, "claimed_id": str(claimed)[:64]})
            return exc

        if principal is not None:
            if not self.principal_verifier().verify(principal):
                raise refuse("not_authenticated", PrincipalError(f"{action}: the principal is not authenticated"), getattr(principal, "id", ""))
            if m is not None and m.tenant and principal.tenant not in (m.tenant, ALL_TENANTS):
                raise refuse("tenant_mismatch", PrincipalError(f"{action}: the principal does not belong to this mission's tenant"), principal.id)
            return {"approver": principal.id, "principal": principal.record(), "authenticated": True}
        tp = self._active_test_policy()
        if tp is not None and tp.anonymous_operators:
            return {**({"approver": str(actor)[:200]} if str(actor).strip() else {}), "authenticated": False, "basis": f"test_policy:{tp.name}"}
        raise refuse("unauthenticated", PrincipalRequired(f"{action}: an authenticated principal is required (a free-text actor is not an identity)"))

    @staticmethod
    def _principal_binding(binding: str, ident: dict) -> str:
        """Ties an approval's plan/evidence binding to the principal recorded with it, so a replay honours the approval only if
        both are intact."""
        p = ident.get("principal") or {}
        body = _json.dumps({"binding": binding, "id": p.get("id"), "tenant": p.get("tenant"), "method": p.get("method"),
                            "issuer": p.get("issuer")}, sort_keys=True, separators=(",", ":"))
        return "sha256:" + _hashlib.sha256(body.encode()).hexdigest()

    def approve(self, mission_id: str, node_id: str, decision: str = "approve",
                edit: dict | None = None, actor: str = "", *, principal=None) -> Mission:
        # serialised with run(): of several concurrent approvals of one gate, one records and dispatches
        with self._run_lock(mission_id):
            return self._approve_locked(mission_id, node_id, decision, edit, actor, principal)

    def _approve_locked(self, mission_id: str, node_id: str, decision: str = "approve",
                        edit: dict | None = None, actor: str = "", principal=None) -> Mission:
        self._require_execution_authority(mission_id)     # replay boundary (top of the locked body: forks and direct callers pass here too)
        self._require_log_integrity(mission_id, "deciding an approval")
        m = self._missions[mission_id]
        ident = self._operator_identity(mission_id, principal, actor, "approve")
        if ident.get("authenticated"):
            from ..agent_gateway.principals import approval_refusal
            requester = getattr(m.principal, "id", None) or getattr(m.principal, "subject", m.principal) or ""
            refusal = approval_refusal(requester, ident["approver"])
            roles = ident["principal"].get("roles") or ()
            human = (principal.kind == "user" and "requester" not in roles
                     and ({"admin", "approver"}.intersection(roles) or f"writes:decide:{mission_id}" in roles))
            # A charged standing decision applies only to this governed-write mission.
            standing = (principal.kind == "service" and principal.method == "preauthorization"
                        and principal.tenant == m.tenant and principal.id.startswith("preauthorization:")
                        and f"preauthorization:{mission_id}" in roles and decision == "approve" and not edit)
            if refusal or not (human or standing):
                raise PrincipalError(refusal or "approval requires an approver credential")
        # fork-branch approvals are handled (and fail closed) by the fork controller, before the generic guards
        if isinstance(node_id, str) and ":fork:" in node_id and self.forks.owns(mission_id, node_id):   # fork branch approvals
            return self.forks._approve_branch(mission_id, node_id, decision, edit, identity=ident)
        # A terminal mission has nothing to approve: without this a bogus reject re-entered the saga of a
        # COMPENSATION_FAILED mission (consumed retry attempts, duplicate MissionOutcome). The node must also
        # be one that is actually awaiting a human.
        if m.state in (MissionState.SUCCEEDED, MissionState.FAILED, MissionState.COMPENSATION_FAILED,
                       MissionState.CANCELLED):
            raise ApprovalError(f"mission is {m.state.value}; nothing to approve "
                                "(use the compensation routes for a COMPENSATION_FAILED mission)")
        if node_id not in self._parked_nodes(mission_id):
            raise ApprovalError(f"node {node_id!r} has no pending approval")
        pending = self.repo.pending_human(mission_id) or {}
        if pending.get("node_id") != node_id:
            pending = {}
        # a disambiguation gate resolves by an AUTHORITATIVE observation (dominates fusion), not a ban/approve
        if pending.get("kind") == "disambiguation" and pending.get("node_id") == node_id:
            key = pending.get("key")
            value = (edit or {}).get("value")
            # `source_type="human"` so the authoritative answer is not filed
            # under "prior" beside the readings it overruled. A resolution that
            # looks like a guess in the evidence list cannot be told from one
            # later, which defeats the record the gate exists to produce.
            self._world(mission_id).observe(
                key, value, source="human", confidence=100.0,
                source_type="human", source_ref=f"human-task:{pending.get('id', '')}")
            self.store.append("BeliefResolved", mission_id,
                              {"key": key, "value": value, "node_id": node_id, **ident})
            self.store.append("NodeResumed", mission_id, {"node_id": node_id})
            return self.run(mission_id)
        # a verification gate: accept (override) commits the result; reject fails the mission
        if pending.get("kind") == "verification" and pending.get("node_id") == node_id:
            if decision in ("accept", "approve"):
                self.store.append("VerificationOverridden", mission_id, {"node_id": node_id, **ident})
                self.store.append("NodeResumed", mission_id, {"node_id": node_id})
                return self.run(mission_id)     # re-runs; _verify_ok now skips the gate → committed
            self.store.append("VerificationRejected", mission_id, {"node_id": node_id, **ident})
            self.store.append("NodeSkipped", mission_id, {"node_id": node_id})
            plan = self._plans[mission_id]
            self._saga(m, plan, self._world(mission_id))   # a rejected gate unwinds committed upstream effects
            self._fail(m, plan, reason=f"verification rejected {node_id}")
            return m
        if decision == "approve":
            plan = self._plans.get(mission_id)
            target = next((n for n in (plan.graph.nodes if plan else ()) if n.id == node_id), None)
            ceiling = self._ceiling_hold(m, target, edit) if target is not None else None
            if ceiling:
                # Never let an approval stand in for a ceiling, and never answer yes to one that cannot run the step.
                raise CeilingHeld(target.capability, ceiling)
            ttl = _approval_ttl_s()
            parked_at = next((e.ts for e in reversed(self.store.for_mission(mission_id))
                              if e.type == "NodeParked" and e.payload.get("node_id") == node_id), None)
            from .approval import approval_expired  # noqa: PLC0415
            if approval_expired(parked_at, time.time(), ttl):
                # a decision about a situation that has since changed is not a decision: ask again
                self.store.append("ApprovalExpired", mission_id, {"node_id": node_id, "ttl_s": ttl,
                                                                  "parked_at": parked_at})
                raise ApprovalError(f"the approval request for {node_id!r} expired after {int(ttl)}s; "
                                    "re-run the mission to raise a fresh request")
            # The capability, not only the node. `_node_id` is derived from
            # (mission, revision, outcome) and does not contain the capability,
            # so an approval recorded as a bare node id also authorises any
            # OTHER capability later bound to the same outcome at the same
            # revision — and binding is a Context Runtime decision made per
            # compile, with `plan_select` choosing among candidates. A provider
            # swap is exactly when a human's yes should stop applying, because
            # what they approved is not what would run.
            parked = next(e.payload for e in reversed(self.store.for_mission(mission_id))
                          if e.type == "NodeParked" and e.payload.get("node_id") == node_id)
            _shown = parked.get("inputs_sha256")
            granted_at = _wall()
            _binding = self._approval_binding(m, mission_id, node_id)
            self.store.append("ApprovalGranted", mission_id, {
                "node_id": node_id, "edit": copy.deepcopy(edit), **ident,
                "edit_sha256": self._edit_digest(edit),
                "approval_scope": parked.get("approval_scope"), "attempt": parked.get("attempt"),
                **({"principal_binding": self._principal_binding(_binding, ident)} if ident.get("authenticated") else {}),
                # what the approver was SHOWN (inputs_sha256) and what plan/evidence it was GIVEN FOR (binding) are complementary
                **({"inputs_sha256": _shown} if _shown else {}),
                "capability": self._capability_of(mission_id, node_id),
                # Bound to the exact plan + evidence + intent it was given for, and time-limited: a replay only honours
                # an approval whose binding equals the CURRENT one and which has not expired (grant lifetime, distinct from the
                # request TTL in _approval_ttl_s(), which bounds how long an UNANSWERED request stays answerable).
                "binding": _binding,
                "granted_at": granted_at, "expires_at": granted_at + self.approval_grant_ttl_s})
            self.store.append("NodeResumed", mission_id, {"node_id": node_id})
            return self.run(mission_id)
        self.store.append("ApprovalRejected", mission_id, {"node_id": node_id, **ident})
        self.store.append("NodeSkipped", mission_id, {"node_id": node_id})
        plan = self._plans[mission_id]
        self._saga(m, plan, self._world(mission_id))   # a rejected gate unwinds committed upstream effects
        self._fail(m, plan, reason=f"human rejected {node_id}")
        return m

    def _assignee(self, node) -> str:
        # in prod: resolved via the permissions plane; here, first matching policy ref or "operator"
        return "approver"

    # ── sagas / failure / success ──────────────────────────────────────────────
    def _saga(self, m: Mission, plan: ExecutionPlan, world: WorldState, *, authorizer=None) -> None:
        """Explicit-only compensation (docs/COMPENSATION.md): see compensation_runner.run_saga. Compensations are side effects too:
        they reach tools only through _executor_for, which enforces the replay authorization, and each undo is authorized when it is
        about to run (``_compensation_authority``)."""
        self._require_execution_authority(m.id)     # replay boundary at the entry: run_saga settles/writes events even when nothing is undone
        from .compensation_runner import run_saga  # noqa: PLC0415
        run_saga(self, m, plan, authorizer)

    def _run_compensation(self, m: Mission, plan: ExecutionPlan, authorizer=None) -> None:
        """What a person's retry or approval of a compensation runs. The AOS-DD runtime adds the undo of an uncommitted effect."""
        from .compensation_runner import run_saga  # noqa: PLC0415
        run_saga(self, m, plan, authorizer)

    def _compensate_permission(self, scope: str) -> str:
        from ..evidence_query.authz import _SCOPE  # noqa: PLC0415
        if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
            raise ValueError("invalid permission scope")
        return f"mission.{scope}.compensate"

    def _compensation_authority(self, m: Mission, node, authorizer=None, *, approved: bool = False):
        """-> (Decision, basis): may the undo of this applied node run RIGHT NOW? The forward step's authorization is not consulted.

        CURRENT authority decides, whoever asks: the owner's ``compensate:<capability>`` grant (revocation and expiry included) or,
        outside production and with no envelope, the explicit test policy's ``compensate`` list. An explicit operator action
        (``authorizer``) is an ADDITIONAL condition and never replaces it. ``approved`` (a recorded ``CompensationApproved``) satisfies
        an ESCALATE of the matching grant, never a DENY."""
        from .authority import Verdict  # noqa: PLC0415
        if authorizer is not None:
            asked, who = authorizer.decide(self, m, node)
            if not asked.allowed or node is None:
                return asked, who
        res, basis = self._current_compensation_authority(m, node)
        if approved and res.verdict is Verdict.ESCALATE:
            res = replace(res, verdict=Verdict.ALLOW)
        return res, basis

    def _compensation_args(self, m: Mission, node) -> dict:
        try:
            return {k: v for k, v in self._resolve_inputs(m, self._world(m.id), node).items() if not str(k).startswith("_")}
        except Exception:  # noqa: BLE001 - selectors then have nothing to match: the check fails closed
            return {}

    def _current_compensation_authority(self, m: Mission, node):
        from .authority import Decision, Verdict  # noqa: PLC0415
        guard = self.authority
        if guard is not None and m.tenant:
            key = self._authority_key(m)
            if key:
                res = guard.check_compensation(key, m.tenant, node.capability, self._compensation_args(m, node))
                if self._lapse_standin(key, res, m, node):
                    # the mission's own authority has lapsed (revoked or expired) and nothing else of it refuses this undo: the owner's
                    # explicit undo authorization, its own envelope, may stand in. It lifts nothing.
                    ukey = self._undo_key_for(m, node)
                    if ukey:
                        ures = guard.check_compensation(ukey, m.tenant, node.capability, self._compensation_args(m, node))
                        if ures.allowed:
                            return ures, f"undo_authorization:{ukey}"
                if res.rule != "no_authority":
                    return res, "envelope"
        if self._production():
            return Decision(Verdict.DENY, "no_authority", "no authority envelope covers the compensation of this mission"), ""
        tp = self._active_test_policy()
        if tp is not None and tp.permits_compensation(node.capability):
            self._note_test_policy(m)
            self.store.append("TestPolicyAuthorized", m.id, {"node_id": node.id, "capability": node.capability, "phase": "compensate",
                                                             "policy": tp.name, "digest": tp.digest()})
            return Decision(Verdict.ALLOW, "test_policy", f"allowed by test policy {tp.name}"), f"test_policy:{tp.name}"
        return Decision(Verdict.DENY, "no_authority",
                        "no authority envelope covers this mission and no explicit test policy lists this capability under compensate"), ""

    def _reserve_compensation(self, m: Mission, node, attempt: int, *, approved: bool = False, claim: "dict | None" = None) -> tuple:
        """Take the ledger reservation for the undo about to be sent. Returns ``(lease_id, refusal)``: a reservation id; or ``""``
        when no ledger applies (no guard, or outside production no envelope: the test policy keeps no counters); or the refusing
        Decision, in which case nothing may be sent."""
        guard = self.authority
        key = self._authority_key(m) if guard is not None and m.tenant else ""
        if not key:
            return "", None
        lease_id = f"{m.id}:{node.id}:undo:a{attempt}"
        spec = self.registry.get(node.undo) if node.undo else None
        cost = getattr(spec, "cost", None)

        def take(k: str):
            return guard.authorize_compensation(
                k, m.tenant, node.capability, self._compensation_args(m, node), lease_id=lease_id, approved=approved,
                cost_usd=float(getattr(cost, "usd", 0.0) or 0.0), tokens=int(getattr(cost, "tokens", 0) or 0),
                lease_meta={"kind": "compensation", "mission_id": str(m.id), "node_id": node.id, "attempt": attempt,
                            "capability": node.undo, "forward_capability": node.capability, "side_effecting": True,
                            "idempotency_key": f"{node.idempotency_key}:undo:{attempt}", "tenant": m.tenant, "authority_key": k,
                            **({"send_claim": claim} if claim else {})})
        res = take(key)
        if not res.allowed and self._lapse_standin(key, res, m, node):
            ukey = self._undo_key_for(m, node)
            if ukey:
                ures = take(ukey)
                if ures.allowed:
                    return lease_id, None
        if res.allowed:
            return lease_id, None
        if res.rule == "no_authority" and not self._production():
            return "", None                      # no envelope covers the mission: ``_compensation_authority`` asked the test policy
        return "", res

    # ── the owner's explicit undo authorization ───────────────────────────────────────────────────────────────────────
    def _undo_permission(self, scope: str) -> str:
        from ..evidence_query.authz import _SCOPE  # noqa: PLC0415
        if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
            raise ValueError("invalid permission scope")
        return f"mission.{scope}.authorize_undo"

    def _undo_authorization(self, mission_id: str) -> "dict | None":
        """The latest undo authorization recorded for this mission and not revoked in the log, else None."""
        found = None
        for e in self.store.for_mission(mission_id):
            if e.type == "UndoAuthorizationIssued":
                found = dict(e.payload)
            elif e.type == "UndoAuthorizationRevoked" and found is not None and e.payload.get("key") == found.get("key"):
                found = None
        return found

    def _lapse_standin(self, key: str, res, m: Mission, node) -> bool:
        """May the undo authorization stand in for the mission's own authority, which refused with ``res``? Only when that authority lapsed
        (revoked or expired) and would otherwise allow this undo: never for a ``forbidden`` entry, a missing grant, a resource scope or
        any other refusal."""
        from .authority import LAPSE_RULES  # noqa: PLC0415
        return (res.verdict.value == "deny" and res.rule in LAPSE_RULES and node is not None
                and self.authority.lapse_only(key, m.tenant, node.capability, self._compensation_args(m, node)))

    def _undo_key_for(self, m: Mission, node) -> str:
        """The envelope key of the undo authorization that covers this node's undo, or ''. It covers only effects the mission had
        applied when it was issued. The log is not trusted for the key: it must be this mission's own (``undo:<mission>:<n>``), and the
        stored envelope must be the one recorded (digest) and issued by the recorded person."""
        auth = self._undo_authorization(m.id)
        if not auth or node is None or node.id not in (auth.get("node_ids") or []):
            return ""
        key = str(auth.get("key") or "")
        prefix = f"undo:{m.id}:"
        if not (key.startswith(prefix) and key[len(prefix):].isdigit()) or self.authority is None:
            return ""
        try:
            env = self.authority.envelopes.get(key)
        except Exception:  # noqa: BLE001 - an unreadable envelope is no authorization
            return ""
        if env is None or env.tenant != m.tenant or env.digest() != auth.get("envelope_digest") \
                or env.principal != (auth.get("issuer") or {}).get("id"):
            return ""
        return key

    def authorize_undo(self, mission_id: str, *, principal, ceiling, reason: str, ttl_s: float = 3600.0,
                       scope: "str | None" = None) -> dict:
        """The owner's explicit authorization to UNDO what this mission already applied, for the case where the mission's own authority
        no longer allows it (revoked, expired). It is a separate envelope of its own (stored and reserved like any other, key
        ``undo:<mission>:<n>``): grants ``compensate:<capability>`` for the capabilities of the effects the mission has applied and nothing
        else, so it allows no forward action; it names those steps; it expires (at most 24 hours); and it is revocable
        (:meth:`revoke_undo_authorization`). It does not lift a revocation: the mission's own authority stays revoked.

        Issued only by an authenticated person (a principal of kind ``user``) who holds ``mission.<scope>.authorize_undo`` on ``ceiling``,
        for this mission's tenant, with a stated reason. Recorded in the mission log as ``UndoAuthorizationIssued``."""
        from .authority import AuthorityEnvelope, AutonomyBudget, COMPENSATE_PREFIX, Grant  # noqa: PLC0415
        from .compensation import max_attempts  # noqa: PLC0415
        from .principal import is_person  # noqa: PLC0415
        from ..evidence_query.authz import allowed  # noqa: PLC0415
        if mission_id not in self._missions:
            raise KeyError(mission_id)
        if self.authority is None:
            raise CompensationNotAuthorized(f"{mission_id}: no authority guard is configured")
        if len(str(reason).strip()) < 8:
            raise ValueError("an undo authorization needs a stated reason of at least a few words")
        if not 0 < float(ttl_s) <= 86400:
            raise ValueError("an undo authorization lasts at most 24 hours")
        with self._run_lock(mission_id):
            self._require_execution_authority(mission_id, principal=principal)       # a rebuilt mission needs its resume grant first
            ident = self._operator_identity(mission_id, principal, "", "authorize_undo")
            if principal is None or not ident.get("authenticated"):
                raise PrincipalRequired("authorize_undo: an authenticated person is required")
            m = self._missions[mission_id]
            sc = str(scope if scope is not None else (m.tenant or "default"))

            def refuse(why: str):
                self.store.append("UndoAuthorizationRefused", mission_id, {"principal": ident["principal"], "scope": sc[:64], "reason": why})
                return CompensationNotAuthorized(f"{mission_id}: {why}")
            if not m.tenant or sc != str(m.tenant):
                raise refuse("scope_tenant_mismatch")
            if not is_person(principal):
                raise refuse("not_a_person")
            if ceiling is None or not allowed(ceiling, principal, self._undo_permission(sc)):
                raise refuse("not_authorized")
            plan = self._plans[mission_id]
            status = self.repo.node_status(mission_id)
            nodes = [n for n in plan.graph.nodes if status.get(n.id) == NodeState.DONE and n.side_effecting and n.undo]
            if not nodes:
                raise refuse("nothing_applied: the mission has no applied step with a declared undo")
            attempts, now = max_attempts(), _time.time()
            per_cap: dict = {}
            usd = tokens = 0.0
            for n in nodes:
                per_cap[n.capability] = per_cap.get(n.capability, 0) + 1
                cost = getattr(self.registry.get(n.undo), "cost", None)
                usd += attempts * float(getattr(cost, "usd", 0.0) or 0.0)
                tokens += attempts * float(getattr(cost, "tokens", 0) or 0)
            serial = sum(1 for e in self.store.for_mission(mission_id) if e.type == "UndoAuthorizationIssued") + 1
            while self.authority.envelopes.get(f"undo:{mission_id}:{serial}") is not None:     # never replace an envelope another process put
                serial += 1
            key = f"undo:{mission_id}:{serial}"
            env = AuthorityEnvelope(
                tenant=m.tenant, principal=principal.id, mission_id=key, goal=f"undo of the applied effects of mission {mission_id}",
                grants=tuple(Grant(COMPENSATE_PREFIX + cap, max_calls=attempts * count, covers_dynamic_risk=True)
                             for cap, count in sorted(per_cap.items())),
                budget=AutonomyBudget(usd=usd, tokens=int(tokens), max_actions=attempts * len(nodes)),
                policy_version="undo-1", issued_at=now, expires_at=now + float(ttl_s),
                revocation_epoch=self.authority.envelopes.epoch(m.tenant))      # current for the tenant, or a tenant-wide revocation would void it at birth
            self.authority.envelopes.put(env)
            rec = {"key": key, "issuer": ident["principal"], "reason": str(reason).strip()[:500], "issued_at": now,
                   "expires_at": env.expires_at, "node_ids": [n.id for n in nodes], "capabilities": sorted(per_cap),
                   "envelope_digest": env.digest(), "grants_only": "compensate"}
            self.store.append("UndoAuthorizationIssued", mission_id, rec)
            return rec

    def revoke_undo_authorization(self, mission_id: str, *, principal, ceiling, reason: str, scope: "str | None" = None) -> dict:
        """Withdraw the mission's current undo authorization (the person and permission are the same as for issuing it). The envelope is
        revoked in the authority store, so it is refused from then on, and the withdrawal is recorded as ``UndoAuthorizationRevoked``."""
        from .principal import is_person  # noqa: PLC0415
        from ..evidence_query.authz import allowed  # noqa: PLC0415
        if mission_id not in self._missions:
            raise KeyError(mission_id)
        with self._run_lock(mission_id):
            self._require_execution_authority(mission_id, principal=principal)
            ident = self._operator_identity(mission_id, principal, "", "revoke_undo_authorization")
            if principal is None or not ident.get("authenticated"):
                raise PrincipalRequired("revoke_undo_authorization: an authenticated person is required")
            m = self._missions[mission_id]
            sc = str(scope if scope is not None else (m.tenant or "default"))
            if not m.tenant or sc != str(m.tenant) or not is_person(principal) or ceiling is None \
                    or not allowed(ceiling, principal, self._undo_permission(sc)):
                self.store.append("UndoAuthorizationRefused", mission_id, {"principal": ident["principal"], "scope": sc[:64], "reason": "not_authorized",
                                                                           "action": "revoke"})
                raise CompensationNotAuthorized(f"{mission_id}: not authorized to revoke the undo authorization")
            auth = self._undo_authorization(mission_id)
            if auth is None:
                raise ValueError("this mission has no undo authorization to revoke")
            if self.authority is not None:
                self.authority.envelopes.revoke(auth["key"])
            rec = {"key": auth["key"], "revoked_by": ident["principal"], "reason": str(reason).strip()[:500], "at": _time.time()}
            self.store.append("UndoAuthorizationRevoked", mission_id, rec)
            return rec

    def compensate(self, mission_id: str, *, principal, ceiling, reason: str, scope: "str | None" = None,
                   node_id: "str | None" = None) -> Mission:
        """EXPLICIT operator compensation of steps the mission already applied (all of them, newest first, or one ``node_id``).

        This is how applied steps are undone when the mission's failure policy would not (PRESERVE_ONLY, a succeeded mission), or
        after an earlier denial that the owner has since lifted. It does NOT override current authority: a denied, revoked or exhausted
        envelope refuses it like any other undo. It needs (1) an authenticated principal for this mission's tenant, (2) the
        permission ``mission.<scope>.compensate`` on ``ceiling`` (default scope: the mission's tenant, else ``default``), checked
        here and again before each step's undo, and (3) a stated reason. Each step still goes through the compensation runner:
        its own request, authorization, execution, read-back and receipt. A mission rebuilt from the log needs ``grant_resume`` first.
        A succeeded or parked mission ends CANCELLED; a failed one stays FAILED, or COMPENSATION_FAILED if anything remains."""
        from .compensation_runner import InterventionError, run_saga  # noqa: PLC0415
        from .compensation_policy import FailurePolicy  # noqa: PLC0415
        if mission_id not in self._missions:
            raise KeyError(mission_id)
        if len(str(reason).strip()) < 8:
            raise ValueError("compensation needs a stated reason of at least a few words")
        with self._run_lock(mission_id):
            self._require_execution_authority(mission_id, principal=principal)
            self._require_log_integrity(mission_id, "compensation")
            ident = self._operator_identity(mission_id, principal, "", "compensate")
            if principal is None:
                self.store.append("PrincipalRefused", mission_id, {"action": "compensate", "reason": "unauthenticated", "claimed_id": ""})
                raise PrincipalRequired("compensate: an authenticated principal is required")
            m = self._missions[mission_id]
            sc = str(scope if scope is not None else (m.tenant or "default"))
            if m.tenant and sc != str(m.tenant):
                self.store.append("CompensationOperatorRefused", mission_id, {"principal": ident["principal"], "scope": sc[:64], "reason": "scope_tenant_mismatch"})
                raise CompensationNotAuthorized(f"{mission_id}: the scope is not this mission's tenant")
            authorizer = _OperatorCompensation(principal, ceiling, sc)
            probe, _basis = authorizer.decide(self, m, None)
            if not probe.allowed:
                self.store.append("CompensationOperatorRefused", mission_id, {"principal": ident["principal"], "scope": sc[:64], "reason": "not_authorized"})
                raise CompensationNotAuthorized(f"{mission_id}: {probe.reason}")
            if m.state is MissionState.RUNNING:
                raise InterventionError("the mission is running; suspend or cancel it before compensating")
            self.store.append("CompensationOperatorRequested", mission_id, {
                "principal": ident["principal"], "scope": sc, "reason": str(reason).strip()[:500], "node_id": node_id, "state": m.state.value})
            plan = self._plans[mission_id]
            from .compensation_runner import recover_unfinished  # noqa: PLC0415
            recover_unfinished(self, m, plan)
            seen = len(self.store.for_mission(mission_id))
            run_saga(self, m, plan, authorizer, FailurePolicy.COMPENSATE_DECLARED, node_id)
            sent = any(e.type == "CompensationAuthorized" for e in self.store.for_mission(mission_id)[seen:])
            out = dict(m.outcome or {})
            if not sent and m.state not in (MissionState.FAILED, MissionState.COMPENSATION_FAILED):
                return m                        # nothing was undone: the mission is not recorded as cancelled by a compensation
            if m.state in (MissionState.FAILED, MissionState.COMPENSATION_FAILED):
                self._set_state(m, MissionState.COMPENSATION_FAILED if out.get("compensation_incomplete") else MissionState.FAILED)
            elif m.state is not MissionState.CANCELLED:
                self.store.append("MissionCancelled", mission_id, {"reason": "operator compensation: " + str(reason).strip()[:200]})
                m.outcome = {**out, "success": False, "reason": "compensated by an operator"}
                self._set_state(m, MissionState.CANCELLED)
            return m

    def compensation_intervention(self, mission_id: str, action: str, *, actor: str = "", reason: str = "",
                                  node_id: str | None = None, principal=None) -> Mission:
        """Guarded operator path for a mission that needs a human after compensation (retry | approve |
        acknowledge | verify_manually). Reached ONLY via the authenticated /missions/{mid}/compensation/*
        routes (control token + tenant check + approver rule); every call records who/when/why in the log.
        Raises compensation_runner.InterventionError (-> 409) on a wrong state or nothing to do."""
        from .compensation_runner import InterventionError, intervene  # noqa: PLC0415
        m = self._missions[mission_id]
        self._require_log_integrity(mission_id, "a compensation intervention")
        ident = self._operator_identity(mission_id, principal, actor, f"compensation.{action}")
        if m.state not in (MissionState.COMPENSATION_FAILED, MissionState.FAILED):
            raise InterventionError(f"mission is {m.state.value}; compensation interventions apply to a failed mission")
        if action in ("retry", "approve"):                  # these send: the replay boundary is checked before anything is reserved
            self._require_execution_authority(mission_id)
        from .compensation_runner import recover_unfinished  # noqa: PLC0415
        recover_unfinished(self, m, self._plans[mission_id])      # an undo a stopped process left authorized or requested is resolved first
        # the route that called this authenticated the credential and applied its role rules: that is the operator's authority for a retry
        authorizer = _OperatorCompensation(principal, None, str(m.tenant or "default")) if principal is not None else None
        from .principal import may_refund_retry  # noqa: PLC0415
        intervene(self, m, action, actor=ident.get("approver", ""), reason=reason, node_id=node_id, identity=ident, authorizer=authorizer,
                  may_refund=may_refund_retry(principal))
        self._set_state(m, MissionState.COMPENSATION_FAILED if (m.outcome or {}).get("compensation_incomplete")
                        else MissionState.FAILED)
        return m

    def _fail(self, m: Mission, plan: ExecutionPlan, reason: str) -> None:
        from .compensation_runner import OUTCOME_KEYS  # noqa: PLC0415
        keep = {k: v for k, v in (m.outcome or {}).items() if k in OUTCOME_KEYS or k.startswith("compensation_")}
        # a failed compensation leaves a forward effect behind: attention state, never plain FAILED/"rolled back"
        self._set_state(m, MissionState.COMPENSATION_FAILED if keep.get("compensation_incomplete")
                        else MissionState.FAILED)
        m.outcome = {"success": False, "reason": reason, **keep}
        self._emit_outcome(m, plan, success=False)
        self._reflect(m)

    def _succeed(self, m: Mission, plan: ExecutionPlan, world: WorldState) -> Mission:
        self._set_state(m, MissionState.SUCCEEDED)
        m.outcome = {"success": True, "world": {k: (b.value if b else None)
                                                for k, b in world.snapshot().items()}}
        self._emit_outcome(m, plan, success=True)
        self._reflect(m)
        return m

    def _emit_outcome(self, m: Mission, plan: ExecutionPlan, success: bool) -> None:
        kind = m.template or "mission"
        ev = MissionOutcomeEvent(
            mission_id=m.id, kind=kind, success=success,
            business_value=(business_value_for(kind, m, overrides=self.business_values)
                            if success else 0.0),
            plan_signature=self._signature(plan),
        )
        self.learning.record(ev)
        # Plan-policy learning (P9b): which plan signature works best per mission kind — shadow-only.
        self.learners.plans.observe(kind, ev.plan_signature, success)
        self.store.append("MissionOutcome", m.id,
                          {"kind": kind, "success": success, "business_value": ev.business_value,
                           "plan_signature": ev.plan_signature})

    def _reflect(self, m: Mission) -> None:
        succeeded = m.state == MissionState.SUCCEEDED
        lesson = reflect(m.id, succeeded, self.repo.timeline(m.id),
                         registry=self.registry, plan=self._plans.get(m.id))
        self.store.append("ReflectionEmitted", m.id,
                          {"success": lesson.success, "failed_assumption": lesson.failed_assumption,
                           "missing_verification": lesson.missing_verification,
                           "better_capability": lesson.better_capability, "evidence": lesson.evidence})

    # ── cockpit views (P6: the human-facing shell) ─────────────────────────────
    def missions(self) -> list[dict]:
        """All missions + state, flagged if a human task is waiting (the cockpit list)."""
        # a mission held back because the log could not be proven stays listed, with the reason: it must never just vanish
        rows = [r for r in self.repo.list_missions() if r["id"] not in self.quarantined or r["id"] in self.unverified]
        for r in rows:
            if r["id"] in self.unverified:
                r["unavailable"] = self.unverified[r["id"]]
            r["awaiting_human"] = self.repo.pending_human(r["id"]) is not None
            r["awaiting_reconciliation"] = bool(self.repo.pending_reconciliation(r["id"]))
        return rows

    def unverified_view(self, mission_id: str) -> "dict | None":
        """What can be said about a mission held back because the log could not be proven, or None when it is not one. The goal and the tenant
        are read from the log's own first record for the mission: they show who and what is affected, and are not vouched for."""
        reason = self.unverified.get(mission_id)
        if reason is None:
            return None
        goal, tenant = None, ""
        try:
            created = next((e for e in self.store.for_mission(mission_id) if e.type == "MissionCreated"), None)
            if created is not None and isinstance(created.payload, dict):
                goal, tenant = created.payload.get("goal"), str(created.payload.get("tenant") or "")
        except Exception:  # noqa: BLE001  - reading what cannot be proven must not hide the reason
            pass
        return {"id": mission_id, "state": "unavailable", "unavailable": reason, "goal": goal, "tenant": tenant,
                "remedy": "The log of this mission cannot be proven intact, so nothing about it is shown as true and nothing is run or decided "
                          "on it. Follow the command in the reason, or restore the log from a backup; then restart the service."}

    def inbox(self) -> list[dict]:
        """Every open human task across all missions — approvals AND disambiguations. A mission held back because its log cannot be
        proven is listed too, as ``unavailable`` with the reason: a person may be waiting on it, and it must not just vanish."""
        items = []
        for mid in self.unverified:
            view = self.unverified_view(mid)
            items.append({"mission_id": mid, "goal": view["goal"], "kind": "unavailable", "reason": view["unavailable"],
                          "unavailable": view["unavailable"], "remedy": view["remedy"]})
        for mid in self.store.mission_ids():
            if mid in self.quarantined:
                continue
            pend = self.repo.pending_human(mid)
            if pend:
                items.append({"mission_id": mid, "goal": self.repo.goal(mid),
                              "kind": pend.get("kind", "approval"), **pend})
            for rec in self.repo.pending_reconciliation(mid):
                items.append({"mission_id": mid, "goal": self.repo.goal(mid), "kind": "reconciliation",
                              "node_id": rec["node_id"], "capability": rec.get("capability"),
                              "lease_id": rec.get("lease_id"), "reason": rec.get("reason", "")})
        return items

    # ── P10: governance console (control surface over the auditable log) ─────────
    def change_policy(self, mission_id: str, *, actor: str, reason: str,
                      grant: list[str] | None = None, revoke: list[str] | None = None,
                      constraints: list[str] | None = None, budget: Budget | None = None,
                      retroactive: bool = False) -> Mission:
        """Versioned mid-flight policy edit. Non-retroactive by default: terminal nodes keep the
        version they ran under; not-yet-terminal nodes see the new grants (the verifier/policy plane
        read them live). A revoke invalidates open approvals; a retroactive revoke that a completed
        side effect relied on is a violation → compensate + fail."""
        if retroactive and revoke:                   # may compensate (execute) - needs the same authority as a run
            self._require_execution_authority(mission_id)
        if grant or (retroactive and revoke):        # a grant is a decision to allow more, and a retroactive revoke may compensate: the log must be provable.
            self._require_log_integrity(mission_id, "changing the policy")    # A plain revoke (tightening) is never refused for lack of proof.
        if grant:
            from .grants import validate  # noqa: PLC0415
            grant = validate(grant, self.registry)      # added grants follow the creation rule: named, known, no '*'
        m = self._missions[mission_id]
        if grant:
            self._refuse_wildcard_combined(mission_id, m, grant, revoke)
        prev = self.governance.policy_version(mission_id)
        before = list(m.policy_refs)
        if grant:
            m.policy_refs = sorted(set(m.policy_refs) | set(grant))
        if revoke:
            m.policy_refs = [p for p in m.policy_refs if p not in set(revoke)]
        if constraints is not None:
            m.constraints = constraints
        if budget is not None:
            m.budget = budget

        graph = self._plans[mission_id].graph
        status = self.repo.node_status(mission_id)
        affected = [n.id for n in graph.nodes if status.get(n.id) not in _TERMINAL]
        ran_under_prev = [n.id for n in graph.nodes if status.get(n.id) in _TERMINAL]
        self.store.append("PolicyChanged", mission_id, {
            "previous_version": prev, "new_version": prev + 1, "actor": actor, "reason": reason,
            "effective_at": now(), "retroactive": retroactive,
            "changes": {"grant": grant or [], "revoke": revoke or [],
                        "constraints": constraints,
                        "budget_usd": budget.usd if budget else None,
                        "budget": ({"usd": budget.usd, "tokens": budget.tokens,
                                    "human_minutes": budget.human_minutes,
                                    "wall_clock_s": budget.wall_clock_s} if budget else None)},
            "affected_nodes": affected, "ran_under_previous": ran_under_prev,
            "before_grants": before, "after_grants": list(m.policy_refs)})

        if revoke:  # a tightening invalidates open approvals on still-pending nodes
            pend = self.repo.pending_human(mission_id)
            candidates = self._approved(mission_id) | ({pend["node_id"]} if pend else set())
            for nid in candidates & set(affected):
                self.store.append("ApprovalInvalidated", mission_id,
                                  {"node_id": nid, "reason": "policy_tightened", "version": prev + 1})

        if retroactive and revoke:  # completed authority-dependent side effects are now violations
            violated = self._retroactive_violations(m, set(revoke), ran_under_prev)
            if violated:
                self.store.append("PolicyViolationDetected", mission_id,
                                  {"nodes": violated, "revoked": list(revoke), "version": prev + 1})
                self._saga(m, self._plans[mission_id], self._world(mission_id))
                self._fail(m, self._plans[mission_id], reason=f"retroactive revoke {revoke}")
        return m

    def _refuse_wildcard_combined(self, mission_id: str, m: Mission, grant: list, revoke: "list | None") -> None:
        """'*' (development opt-in only) stands alone: a change that would leave it next to a named grant, in the live grants or in
        the recorded grants with the change folded in, is refused (``wildcard_combined``) and nothing is changed."""
        from .grants import WILDCARD, InvalidGrants  # noqa: PLC0415
        gone = set(revoke or [])
        recorded = self._recorded_grants(mission_id) or []
        for source, before in (("live", list(m.policy_refs or [])), ("recorded", recorded)):
            after = {g for g in set(before) | set(grant) if g not in gone}
            if WILDCARD in after and len(after) > 1:
                import logging  # noqa: PLC0415
                msg = (f"wildcard_combined: the change would leave '*' together with other grants in the mission's {source} "
                       f"grants {sorted(after)}; '*' stands alone")
                logging.getLogger(__name__).warning("mission %s: policy change refused: %s", mission_id, msg)
                raise InvalidGrants(msg)

    def _retroactive_violations(self, m: Mission, revoked: set, ran_under_prev: list) -> list:
        from .grants import required_permissions  # noqa: PLC0415
        out = []
        for n in self._plans[m.id].graph.nodes:
            if n.id in ran_under_prev and n.side_effecting:
                cap = self.registry.get(n.capability)
                # what the step needed, as the grant rule reads it: a capability that declares no permission needs
                # capability:<name>, so revoking that scope is a violation of the step that ran under it
                if cap and set(required_permissions(cap)) & revoked:
                    out.append(n.id)
        return out

    def suspend(self, mission_id: str, *, actor: str = "", reason: str, principal=None) -> Mission:
        ident = self._operator_identity(mission_id, principal, actor, "suspend")
        m = self._missions[mission_id]
        self.store.append("MissionSuspended", mission_id, {"actor": ident.get("approver", ""), "reason": reason, **ident})
        self._set_state(m, MissionState.PAUSED)
        return m

    def resume(self, mission_id: str, *, actor: str = "", principal=None) -> Mission:
        self._require_execution_authority(mission_id, principal=principal)
        self._require_log_integrity(mission_id, "resuming")
        ident = self._operator_identity(mission_id, principal, actor, "resume")
        m = self._missions[mission_id]
        if m.state != MissionState.PAUSED:
            return m
        self.store.append("MissionResumed", mission_id, {"actor": ident.get("approver", ""), **ident})
        return self.run(mission_id, principal=principal)

    def promote_recommendation(self, kind: str, subject: str, *, actor: str):
        """Governance-driven promotion of a P9b recommendation — the auditable mutation that lets a
        learned routing/model/plan choice affect production."""
        rec = next((r for r in self.learners.recommendations()
                    if r.kind == kind and r.subject == subject), None)
        if rec is None:
            raise KeyError(f"no recommendation for {kind}/{subject}")
        self.learners.promote(rec, actor=actor)
        self.store.append("RecommendationPromoted", "governance",
                          {"kind": kind, "subject": subject, "recommended": rec.recommended,
                           "lift": rec.lift, "actor": actor})
        return rec

    # ── P11: cross-mission resource scheduling (fair-share + admission control) ──
    def run_batch(self, mission_ids: list[str], *, pools: dict,
                  priorities: dict | None = None, deadlines: dict | None = None,
                  owners: dict | None = None, aging_rate: float = 1.0) -> dict:
        """Run several missions competing for scarce resources (pools) under fair-share admission
        control. Each mission's demand is estimated from its plan; admitted missions run (to
        completion or their next human gate) and release their reservation. Returns the admission
        order — deterministic, so replay reproduces it."""
        for mid in mission_ids:                      # all-or-nothing: no mission runs if any is not authorized
            self._require_execution_authority(mid)
        sched = CrossMissionScheduler(pools, aging_rate=aging_rate)
        priorities, deadlines, owners = priorities or {}, deadlines or {}, owners or {}
        for mid in mission_ids:
            sched.submit(ResourceRequest(
                mid, estimate_demand(self._plans[mid]),
                priority=priorities.get(mid, 0), deadline=deadlines.get(mid),
                owner=owners.get(mid, "default")))
        order, remaining = [], set(mission_ids)
        while remaining:
            admitted = sched.admit()
            if not admitted:
                break                        # nothing fits — infeasible contention, avoid a spin
            for mid in admitted:
                self.run(mid)                # run to completion or the next human gate
                sched.release(mid)           # yield the reservation (a parked mission isn't holding it)
                order.append(mid)
                remaining.discard(mid)
        self.store.append("BatchScheduled", "scheduler",
                          {"order": order, "unscheduled": sorted(remaining), "pools": pools})
        return {"order": order, "unscheduled": sorted(remaining), "final_pools": sched.snapshot()}

    def governance_console(self) -> dict:
        """The Agentic-OS control surface: per-mission policy version + grants + state, the global
        approval queue, live recommendations, and every auditable intervention."""
        missions = []
        for r in self.missions():
            mid = r["id"]
            m = self._missions.get(mid)
            missions.append({**r, "policy_version": self.governance.policy_version(mid),
                             "grants": list(m.policy_refs) if m else [],
                             "budget_usd": m.budget.usd if m else None,
                             "interventions": self.governance.interventions(mid)})
        return {"missions": missions, "approval_queue": self.inbox(),
                "recommendations": [to_jsonable(r) for r in self.learners.recommendations()]}

    def _node_decisions(self, mission_id: str) -> dict:
        """Per-node EXPLAIN — the decision transparency the Context Runtime ships (redevops.io/explain):
        for each node, why this capability was chosen over alternatives, its capability confidence
        (declared, or the learned success rate when adaptive confidence is opted in), cost, and the ranked
        candidates that could have satisfied the step."""
        plan = self._plans.get(mission_id)
        if not plan:
            return {}
        allcaps = list(self.registry.all())
        by_name = {c.name: c for c in allcaps}
        out: dict[str, dict] = {}
        for n in plan.graph.nodes:
            spec = by_name.get(n.capability)
            outcome = n.produces
            alts = sorted(
                [c for c in allcaps if outcome and outcome in (c.provides or []) and c.name != n.capability],
                key=lambda c: -getattr(c, "confidence", 0.0))
            cost = n.cost
            out[n.id] = {
                "capability": n.capability, "operator": n.operator, "produces": outcome,
                "confidence": round(spec.confidence, 3) if spec else None,
                "cost_usd": round(cost.usd, 4) if cost else 0.0,
                "latency_ms": cost.latency_ms if cost else 0,
                "estimated_value": spec.estimated_value if spec else None,
                "gated": bool(n.approval_required),
                "reason": (f"sole provider of `{outcome}`" if not alts
                           else f"top of {len(alts) + 1} candidates by capability confidence"),
                "alternatives": [{"capability": c.name, "operator": c.operator,
                                  "confidence": round(getattr(c, "confidence", 0.0), 3)} for c in alts[:4]],
            }
        return out

    def explain(self, mission_id: str) -> dict:
        """Mission-scope EXPLAIN over the world-state timeline: what ran, the resulting world
        state, what's waiting on a human, and what the loops have learned."""
        tl = self.repo.timeline(mission_id)
        steps = [e for e in tl if e["type"] in ("NodeSucceeded", "NodeParked", "NodeFailed",
                                                "NodeCompensated", "NodeCompensationFailed", "CompensationRequested",
                                                "CompensationAuthorized", "CompensationExecuted", "CompensationVerified",
                                                "CompensationFailed", "BeliefDisputed", "BeliefResolved",
                                                "VerificationFailed")]
        world = {k: (b.value if b else None) for k, b in self._world(mission_id).snapshot().items()}
        st = self.repo.state(mission_id)
        comp_failed: dict[str, str] = {}
        for e in tl:                     # derived from the log, so it survives restart/rehydrate
            if e["type"] == "NodeCompensationFailed":
                comp_failed[e["payload"]["node_id"]] = e["payload"].get("reason", "")
            elif e["type"] == "NodeCompensated":
                comp_failed.pop(e["payload"]["node_id"], None)
        return {"mission_id": mission_id, "goal": self.repo.goal(mission_id),
                "compensation_incomplete": bool(comp_failed), "compensation_remaining": comp_failed,
                "compensation": compensation_summary(self.store.for_mission(mission_id)),
                "not_reversible": ((self._missions.get(mission_id).outcome or {}).get("not_reversible", [])
                                   if self._missions.get(mission_id) else []),
                "state": st.value if st else None, "steps": steps, "world_state": world,
                "authority": {"basis": self._authority_basis(mission_id), **self.authority_posture()},
                "pending_human": self.repo.pending_human(mission_id),
                "evidence": self.evidence.ledger(mission_id),
                "decisions": self._node_decisions(mission_id),
                "learning": self.learning.policy(),
                "recommendations": [to_jsonable(r) for r in self.learners.recommendations()]}

    # ── restart / rehydrate ────────────────────────────────────────────────────
    def rehydrate_for_service(self, mission_id: str, policy_refs: list[str] | None = None,
                              inputs: dict | None = None, policy: "MissionPolicy | None" = None) -> Mission:
        """``rehydrate`` for a caller that will go on to RUN the mission without a human (boot, goal loop, revenue runner, billing
        hand-off). Without a configured :class:`ServiceResume` it is exactly ``rehydrate``: the mission is restored read-only and a later
        ``run`` raises ``ResumeNotAuthorized`` (the default). With one, the service principal is checked against the permission plane for
        ``evidence.<mission tenant>.resume`` and the grant is recorded (``ReplayAuthorized``/``ReplayRefused``)."""
        m = self.rehydrate(mission_id, policy_refs, inputs, policy)
        sr = self.service_resume
        if sr is not None:
            self.grant_resume(mission_id, principal=sr.principal, ceiling=sr.ceiling,
                              scope=str(getattr(m, "tenant", "") or "default"), action="resume")
        return m

    def rehydrate(self, mission_id: str, policy_refs: list[str] | None = None,
                  inputs: dict | None = None, policy: "MissionPolicy | None" = None) -> Mission:
        """Rebuild a mission from the log (see ``_rehydrate``). If any step fails, nothing of the half-built
        mission stays registered: it cannot be listed, fetched or approved."""
        existed = mission_id in self._missions
        try:
            return self._rehydrate(mission_id, policy_refs, inputs, policy)
        except BaseException:
            if not existed:
                self._missions.pop(mission_id, None)
                self._plans.pop(mission_id, None)
                getattr(self, "_executors", {}).pop(mission_id, None)
                with self._run_locks_guard:
                    self._run_locks.pop(mission_id, None)
            raise

    def _rehydrate(self, mission_id: str, policy_refs: list[str] | None = None,
                   inputs: dict | None = None, policy: "MissionPolicy | None" = None) -> Mission:
        """EXACT REPLAY — rebuild a mission from the event log after a restart and reproduce the SEALED
        decision path: recompile the deterministic plan pinned to the ORIGINAL evidence identity, verify
        it reproduces the sealed plan signature/fingerprint + ContextEpoch, and fail closed
        (``ReplayDivergence`` / ``ReplayError``) rather than silently substitute a divergent plan. This
        reconstructs/verifies the historical decision; it does NOT execute — ``run()`` resumes from the
        folded state under the normal gates, and ``re_evaluate`` is the explicit re-plan against current
        evidence.

        **Authority is restored, never invented.** This used to pass
        `policy_refs=["*"]` with a note that grants would be re-resolved in
        production, because `MissionCreated` did not record them — so replay
        did not reconstruct the mission, it reconstructed a strictly more
        permissive one. Since `compile_intent` fails closed on a missing grant,
        a mission that had been legitimately refused under a restrictive policy
        would compile and run on restart, and the event log would show it
        succeeding with no record of what changed.

        A log written before policy was recorded genuinely does not say what
        was permitted. Rehydrating it as `["*"]` fabricates an authority nobody
        granted, so it raises instead, and a caller holding the grants from the
        permissions plane may pass them explicitly.

        This is deliberately stricter than the approval grandfathering in
        `_approved`. Being lenient about a recorded fact is not the same as
        manufacturing an unrecorded one — one keeps a narrow permission alive,
        the other invents a broad one.
        """
        # a log that cannot be proven whole and unmodified is not replayed: no check and a failed check both refuse
        self._require_log_integrity(mission_id, "replay")
        goal = self.repo.goal(mission_id)
        created = next((e for e in self.store.for_mission(mission_id) if e.type == "MissionCreated"), None)
        if created is None:
            raise ReplayError(f"{mission_id}: the log holds no MissionCreated record for this mission; there is nothing to replay")
        recorded = created.payload.get("policy_refs")
        if policy_refs is None and recorded is None:
            raise UnrecoverableAuthority(
                f"{mission_id}: MissionCreated records no policy_refs, so what "
                "this mission was permitted to do cannot be reconstructed. "
                "Pass `policy_refs=` from the permissions plane, or accept that "
                "this log predates authority recording — but do not let it "
                "replay as a wildcard.")
        recorded_grants = self._recorded_grants(mission_id)
        if recorded_grants is not None:
            # what the event store says the mission was granted is admitted again, under this runtime's registry
            problem = self._grants_problem(recorded_grants)
            if problem:
                raise UnrecoverableAuthority(f"{mission_id}: the recorded grants are not valid here: {problem}")
        if policy_refs is not None:
            from .grants import InvalidGrants, validate  # noqa: PLC0415
            try:
                policy_refs = validate(policy_refs, self.registry, require=False)
            except InvalidGrants as e:
                raise UnrecoverableAuthority(f"{mission_id}: {e}") from e
            if recorded_grants is not None and set(policy_refs) - set(recorded_grants):
                # resume and retry run under the grants the log records; a caller may narrow them, never widen them
                raise UnrecoverableAuthority(
                    f"{mission_id}: rehydrate cannot widen the recorded grants "
                    f"(not recorded: {sorted(set(policy_refs) - set(recorded_grants))})")
        # A named MissionPolicy is part of the sealed fingerprint; it is restored from the recorded body (or
        # supplied by the caller) and must match the recorded digest, otherwise replay fails closed.
        want_digest = created.payload.get("policy_digest")
        if policy is None and created.payload.get("policy_body"):
            policy = MissionPolicy.from_dict(created.payload["policy_body"])
        if want_digest and (policy is None or policy.digest() != want_digest):
            raise ReplayError(f"{mission_id}: the mission's recorded policy cannot be restored "
                              "(not recorded, or does not match its recorded digest)")
        from .grants import InvalidGrants as _InvalidGrants  # noqa: PLC0415
        try:
            pg = self._policy_grants(policy)
        except _InvalidGrants as e:
            raise UnrecoverableAuthority(f"{mission_id}: {e}") from e
        if pg and (self._grants_problem(pg) or set(pg) - set(recorded_grants or [])):
            raise UnrecoverableAuthority(f"{mission_id}: the recorded MissionPolicy grants {sorted(pg)} are not valid here or "
                                         "are not among the mission's recorded grants")
        recorded_budget = created.payload.get("budget")
        budget = Budget(**{k: v for k, v in recorded_budget.items() if k in Budget.__dataclass_fields__}) \
            if isinstance(recorded_budget, dict) else Budget()
        tenant_id = created.payload.get("tenant") or ""
        if not isinstance(recorded_budget, dict) and tenant_id:
            # a log from before budgets were recorded: take the tighter of the default and the tenant's ceiling
            from .control_auth import tenant_limits  # noqa: PLC0415
            _refs, cap = tenant_limits(tenant_id)
            if cap is not None and cap < budget.usd:
                import logging  # noqa: PLC0415
                logging.getLogger(__name__).warning("mission %s: no recorded budget; clamped to the tenant ceiling",
                                                    mission_id)
                budget = Budget(usd=cap, tokens=budget.tokens, human_minutes=budget.human_minutes,
                                wall_clock_s=budget.wall_clock_s)
        active = self._active_plan_record(mission_id)
        # The resolved template, when the log has one. Falling back to
        # `MissionCreated` keeps pre-existing logs working — and those are
        # exactly the logs where the template is the caller's request rather
        # than the planner's answer, so they re-derive it and this method's
        # signature check is what stands between that and a silent swap.
        template = (active or {}).get("template") or created.payload.get("template")

        sel = created.payload.get("selected_capability") or ""
        digest = created.payload.get("inputs_sha256") or ""
        recorded_inputs = created.payload.get("inputs")
        # Input VALUES are not in the ledger by default: they must be re-supplied and are verified against the
        # recorded digest (fail closed). Without them the selected node is not run (see _inputs_unavailable).
        if sel and inputs is not None:
            supplied = strip_approval_keys(dict(inputs))
            if digest and self._inputs_digest(supplied) != digest:
                raise ReplayError(f"{mission_id}: supplied inputs do not match the recorded inputs_sha256; "
                                  "refusing to replay with different inputs")
            restored = supplied
        elif sel and recorded_inputs is not None:
            restored = strip_approval_keys(dict(recorded_inputs))
        else:
            restored = {}
        unavailable = bool(sel and digest and inputs is None and recorded_inputs is None)
        m = Mission(goal=goal or "", template=template,
                    constraints=created.payload.get("constraints", []),
                    selected_capability=sel,
                    bind_selected=bool(sel and created.payload.get("bind_selected")),
                    inputs=restored, inputs_unavailable=unavailable,
                    intervention_id=created.payload.get("intervention_id") or "",
                    failure_policy=created.payload.get("failure_policy") or "",
                    default_failure_policy=created.payload.get("default_failure_policy") or "",
                    default_policy_source=created.payload.get("default_policy_source") or "",
                    default_policy_warning=created.payload.get("default_policy_warning") or "",
                    policy_refs=list(policy_refs if policy_refs is not None else recorded),
                    allowed_capabilities=list(created.payload.get("allowed_capabilities") or []),
                    policy=policy, budget=budget, tenant=created.payload.get("tenant") or "",
                    principal=created.payload.get("principal"),
                    # v0.2.x: replay carries the original evidence identity back, so the rehydrated
                    # mission resolves the SAME sealed intent + evidence it was created from.
                    intent_content_hash=created.payload.get("intent_content_hash", ""),
                    evidence_refs=list(created.payload.get("evidence_refs", [])))
        m.id = mission_id
        if not self._gateway_origin_valid(m, created):
            raise ReplayError("the delegating gateway authority changed")
        for _e in self.store.for_mission(mission_id):          # a recorded operator re-resolution is part of the history
            if _e.type == "DefaultPolicyReresolved" and _e.payload.get("to"):
                m.default_failure_policy, m.default_policy_source = _e.payload["to"], "reresolved"
        m.state = self.repo.state(mission_id) or MissionState.PLANNING
        self._missions[mission_id] = m
        self._reconstructed.add(mission_id)          # reconstruction is read-only; executing it needs `grant_resume`
        self._resume_grants.pop(mission_id, None)

        # A mission created from a sealed intent replans from that intent, which
        # the log carries whole. Storing only `intent_hash` would prove the
        # intent had not changed and be unable to reconstruct it, sending replay
        # back to the goal string — the one input this path exists to not read.
        stored = created.payload.get("intent")
        if stored is not None:
            from runtime_contracts import intent_from_json

            from .from_intent import IntentPlanner

            planner, context = IntentPlanner(), {
                "verified_intent": intent_from_json(stored)}
        elif m.bind_selected:
            from .planner import ExplicitCapabilityPlanner
            planner, context = ExplicitCapabilityPlanner(self._scoped(m)), {"capability": m.selected_capability}
        else:
            planner, context = self.planner, {}

        intent = planner.plan(mission_id, m.goal, {"template": m.template, **context})
        plan = compile_intent(m, intent, LocalContextRuntime(self._scoped(m)), revision=1, reason="rehydrate")

        if active is not None:
            recorded_signature = active.get("signature")
            rebuilt = self._signature(plan)
            if recorded_signature is not None and rebuilt != recorded_signature:
                raise ReplayDivergence(
                    f"{mission_id}: the log describes {recorded_signature!r} "
                    f"and this build produces {rebuilt!r}. Replay would fold "
                    "the original's execution events into a different program "
                    "under its id. If the new program is the intended one, "
                    "plan a new mission — that is what a new program is.")

        self._plans[mission_id] = plan
        m.active_plan_id = plan.id
        dispatched: dict[str, int] = {}
        for _e in self.store.for_mission(mission_id):          # the node attempt survives a restart (reservations are keyed by it)
            if _e.type == "NodeDispatched":
                dispatched[_e.payload.get("node_id", "")] = dispatched.get(_e.payload.get("node_id", ""), 0) + 1
        for _n in plan.graph.nodes:
            _n.attempts = max(int(_n.attempts or 0), dispatched.get(_n.id, 0))

        # Verify exact replay reproduced the sealed plan + evidence identity (fail closed on drift).
        sealed = self._last_plan_meta(mission_id)
        if sealed:
            got_fp = plan_fingerprint(self._signature(plan), security=self._security_envelope(m))
            want_fp = sealed.get("plan_fingerprint", "")
            if want_fp and got_fp != want_fp:
                self.store.append("ReplayDivergence", mission_id,
                                  {"kind": "plan_fingerprint", "expected": want_fp, "got": got_fp})
                raise ReplayError(
                    f"replay could not reproduce the sealed plan for {mission_id}: "
                    f"fingerprint {got_fp} != {want_fp} (templates/registry drifted — use re_evaluate)")
            got_epoch = epoch_from_refs(
                m.evidence_refs, pins=[m.intent_content_hash] if m.intent_content_hash else []).id
            want_epoch = sealed.get("context_epoch_id", "")
            if want_epoch and got_epoch != want_epoch:
                self.store.append("ReplayDivergence", mission_id,
                                  {"kind": "context_epoch", "expected": want_epoch, "got": got_epoch})
                raise ReplayError(
                    f"replay could not reproduce the sealed ContextEpoch for {mission_id}: "
                    f"{got_epoch} != {want_epoch}")
            m.context_epoch_id = want_epoch or got_epoch
        # Authority recorded by later PolicyChanged events (revokes, grants, tightened constraints/budget) is
        # folded in only AFTER the sealed plan is verified, so the live mission ends up as it was before the restart.
        self._fold_policy_changes(m)
        if recorded_grants is not None and policy_refs is not None:
            m.policy_refs = [g for g in m.policy_refs if g in set(policy_refs)]     # a narrowing stays narrowed
        if recorded_grants is None:
            # A log from before grants were recorded: the grants the caller supplied from the permissions plane become the
            # recorded ones, so the execution-boundary check (and every later resume) reads them from the log.
            self.store.append("GrantsRestored", mission_id, {"policy_refs": list(m.policy_refs),
                                                             "reason": "MissionCreated recorded no policy_refs"})
        m.outcome = self._outcome_from_log(m)
        return m

    def _fold_policy_changes(self, m: Mission) -> None:
        grants = list(m.policy_refs)
        for e in self.store.for_mission(m.id):
            if e.type != "PolicyChanged":
                continue
            ch = e.payload.get("changes") or {}
            if ch.get("grant"):
                grants = sorted(set(grants) | set(ch["grant"]))
            if ch.get("revoke"):
                grants = [g for g in grants if g not in set(ch["revoke"])]
            if ch.get("constraints") is not None:
                m.constraints = list(ch["constraints"])
            if isinstance(ch.get("budget"), dict):
                m.budget = Budget(**{k: v for k, v in ch["budget"].items() if k in Budget.__dataclass_fields__})
            elif ch.get("budget_usd") is not None:        # older record: only the dollar figure was kept
                m.budget = Budget(usd=ch["budget_usd"], tokens=m.budget.tokens,
                                  human_minutes=m.budget.human_minutes, wall_clock_s=m.budget.wall_clock_s)
        m.policy_refs = grants

    def _outcome_from_log(self, m: Mission) -> dict | None:
        """A terminal mission's outcome, rebuilt from the log on rehydrate — the same shape `_succeed`/`_fail`
        set on the live run (the world is folded from the same ObservationWritten events). Without this a
        resumed process sees `state=succeeded` with `outcome=None` and has to re-derive results itself.
        Non-terminal missions keep `None` (they have no outcome yet)."""
        if m.state is MissionState.SUCCEEDED:
            return {"success": True, "world": {k: (b.value if b else None)
                                               for k, b in self._world(m.id).snapshot().items()}}
        if m.state in (MissionState.FAILED, MissionState.COMPENSATION_FAILED):
            why = next((e for e in reversed(self.store.for_mission(m.id))
                        if e.type in ("NodeFailed", "ApprovalRejected", "VerificationRejected", "MissionBlocked")),
                       None)
            reason = (why.payload.get("reason") or why.payload.get("error") or why.type) if why else "failed"
            from .compensation_runner import outcome_from_log  # noqa: PLC0415
            return {"success": False, "reason": reason, **outcome_from_log(self, m.id)}
        return None

    def _last_plan_meta(self, mission_id: str) -> dict | None:
        """The latest PlanCreated payload for a mission (the sealed plan identity to replay against)."""
        meta = None
        for e in self.store.for_mission(mission_id):
            if e.type == "PlanCreated":
                meta = e.payload
        return meta

    def re_evaluate(self, mission_id: str, *, verified_intent: Any = None,
                    cause: str = "re-evaluation") -> Mission:
        """EXPLICIT RE-EVALUATION — the deliberate counterpart to exact replay. Re-plan the mission
        against *current* evidence (a freshly sealed ``verified_intent`` if Discovery re-ran, else the
        mission's current evidence), producing a NEW revision that may differ from the sealed one. The
        difference is recorded explainably (``PlanReevaluated``: old/new plan fingerprint + ContextEpoch).

        Unlike ``rehydrate``, this is allowed to produce a different plan — it is not replay. It does not
        itself execute; the new plan runs through the normal ``run()`` gates."""
        m = self._missions.get(mission_id) or self.rehydrate(mission_id)
        self._require_execution_authority(mission_id, need="reexecute")   # a new program needs the re-execute grant
        self._require_log_integrity(mission_id, "re-planning")
        unresolved = self._steps_without_outcome(mission_id)
        if unresolved:
            raise ReplanRefused(f"{', '.join(unresolved)}: sent with no recorded outcome; reconcile it before planning again")
        before = self._last_plan_meta(mission_id) or {}
        old_fp, old_epoch = before.get("plan_fingerprint", ""), m.context_epoch_id
        # adopt the current evidence identity (re-sealed intent = Discovery re-ran against new evidence)
        if verified_intent is not None:
            identity = _intent_identity(verified_intent)
            m.intent_content_hash = identity.get("intent_content_hash", m.intent_content_hash)
            if "evidence_refs" in identity:
                m.evidence_refs = identity["evidence_refs"]
        rev = int(before.get("revision", 1)) + 1
        self._plan_and_gate(m, revision=rev, reason=f"re-evaluate: {cause}")
        after = self._last_plan_meta(mission_id) or {}
        new_fp, new_epoch = after.get("plan_fingerprint", ""), m.context_epoch_id
        self.store.append("PlanReevaluated", mission_id, {
            "cause": cause, "revision": rev,
            "old_plan_fingerprint": old_fp, "new_plan_fingerprint": new_fp,
            "old_context_epoch_id": old_epoch, "new_context_epoch_id": new_epoch,
            "plan_changed": bool(old_fp) and old_fp != new_fp,
            "evidence_changed": bool(old_epoch) and old_epoch != new_epoch,
        })
        return m

    def _active_plan_record(self, mission_id: str) -> dict | None:
        """The `PlanCreated` payload for the plan that was last activated.

        Not simply the last `PlanCreated`: a re-plan can create a candidate
        that is never activated, and comparing against a plan the mission never
        ran would refuse a replay that is perfectly faithful.
        """
        events = list(self.store.for_mission(mission_id))
        activated = [e for e in events if e.type == "PlanActivated"]
        if not activated:
            return None
        plan_id = activated[-1].payload.get("plan_id")
        for event in reversed(events):
            if event.type == "PlanCreated" and event.payload.get("plan_id") == plan_id:
                return event.payload
        return None

    # ── helpers ────────────────────────────────────────────────────────────────
    def _capability_of(self, mission_id: str, node_id: str) -> str:
        plan = self._plans.get(mission_id)
        if plan is None:
            return ""
        for node in plan.graph.nodes:
            if node.id == node_id:
                return node.capability
        return ""

    def _approved(self, mission_id: str, plan=None) -> set[str]:
        """Approved node ids, minus any that no longer apply.

        Three ways an approval stops counting, and only the first was checked:

        a mid-flight policy change invalidated it (P10) — a tightened policy
        forces re-approval under the new grants;

        the mission was re-planned to a new revision — node ids embed the
        revision, so consent given for the plan it replaced simply does not
        match;

        **the capability bound to the outcome changed.** This one was invisible
        because the approval recorded only a node id, which does not contain
        the capability. A human who approved `pay.invoice` satisfying `paid`
        was also approving whatever else got bound to `paid` afterwards.

        Approvals recorded before the capability was stored are grandfathered
        rather than refused. Failing closed on them would park missions that
        have already run and succeeded, which changes the outcome of history on
        replay — a worse fault than the one it would close, and one this
        project has a name for.
        """
        granted, invalidated, payloads = {}, set(), {}
        for e in self.store.for_mission(mission_id):
            if e.type == "ApprovalGranted":
                granted[e.payload["node_id"]] = e.payload.get("capability")
                invalidated.discard(e.payload["node_id"])      # a later grant supersedes an earlier invalidation
                payloads[e.payload["node_id"]] = e.payload
            elif e.type == "ApprovalInvalidated":
                invalidated.add(e.payload["node_id"])

        current = {n.id: n.capability for n in plan.graph.nodes} if plan else {}
        still_applies = set()
        for node_id, approved_capability in granted.items():
            if approved_capability is None:
                # Recorded before the capability was stored. Kept, and marked:
                # an unscoped approval is not equivalent to a scoped one, and
                # replay evidence should not imply the old event contained
                # information it never held.
                self._legacy_approvals.add(node_id)
                still_applies.add(node_id)
                continue
            if node_id in current and current[node_id] != approved_capability:
                continue
            still_applies.add(node_id)
        out = still_applies - invalidated
        if plan is not None and mission_id in self._reconstructed:
            out = self._bound_only(mission_id, out, payloads)
        return out

    def _bound_only(self, mission_id: str, node_ids: set, payloads: dict) -> set:
        """Replay rule: of the cached approvals, honour only those bound to the CURRENT plan/evidence/intent and not
        expired. Everything else is evidence of a past decision and the node goes back to its gate; each refusal is
        recorded once per (node, reason)."""
        m = self._missions[mission_id]
        keep = set()
        for nid in node_ids:
            p = payloads.get(nid, {})
            reason = ""
            if not p.get("binding"):
                reason = "unbound"
            elif p["binding"] != self._approval_binding(m, mission_id, nid):
                reason = "binding_mismatch"
            elif p.get("principal") is not None and p.get("principal_binding") != self._principal_binding(p["binding"], p):
                reason = "principal_binding_mismatch"       # the recorded approver was changed after the fact
            elif float(p.get("expires_at") or 0) < _wall():
                reason = "expired"
            if not reason:
                keep.add(nid)
            elif (mission_id, nid, reason) not in self._not_honoured:
                self._not_honoured.add((mission_id, nid, reason))
                self.store.append("ApprovalNotHonoured", mission_id, {"node_id": nid, "reason": reason})
        return keep

    # ── replay boundary ──────────────────────────────────────────────────────
    def is_reconstructed(self, mission_id: str) -> bool:
        return mission_id in self._reconstructed

    def _binding_base(self, m: Mission, mission_id: str) -> dict:
        plan = self._plans.get(mission_id)
        fp = ""
        if plan is not None:
            fp = plan_fingerprint(self._signature(plan), security=self._security_envelope(m))
        return {"mission_id": mission_id, "plan_fingerprint": fp, "context_epoch_id": getattr(m, "context_epoch_id", "") or "",
                "intent_content_hash": getattr(m, "intent_content_hash", "") or "",
                "evidence_refs": sorted(getattr(m, "evidence_refs", []) or [])}

    def _approval_binding(self, m: Mission, mission_id: str, node_id: str) -> str:
        """sha256 over the plan fingerprint, ContextEpoch, intent hash, evidence refs, node and its capability."""
        body = dict(self._binding_base(m, mission_id), node_id=node_id, capability=self._capability_of(mission_id, node_id))
        return "sha256:" + _hashlib.sha256(_json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def _require_execution_authority(self, mission_id: str, need: str | None = None, principal=None) -> None:
        if mission_id not in self._reconstructed:
            return
        g = self._resume_grants.get(mission_id)
        if g is None or g["expires_at"] < _wall():
            raise ResumeNotAuthorized(f"{mission_id}: reconstructed from the log; resuming it needs a current resume authorization")
        if principal is not None and g.get("principal_id") and getattr(principal, "id", None) != g["principal_id"]:
            raise ResumeNotAuthorized(f"{mission_id}: the resume authorization was granted to another principal")
        if need == "reexecute" and g["action"] != "reexecute":
            raise ResumeNotAuthorized(f"{mission_id}: re-planning needs the re-execute authorization")

    def _may_dispatch(self, mission_id: str) -> bool:
        """False for a mission rebuilt from the log that has no current resume authorization."""
        try:
            self._require_execution_authority(mission_id)
        except ResumeNotAuthorized:
            return False
        return True

    def grant_resume(self, mission_id: str, *, principal, ceiling, scope: str, action: str = "resume") -> dict:
        """Ask the permission plane whether ``principal`` may ``action`` (``resume`` | ``reexecute``) on ``scope`` and,
        if so, open a short-lived grant on this mission. Refusals are recorded in the log and raise. The grant is
        NOT an approval: nodes behind a gate still need a currently valid, bound approval."""
        self._check_resume_permission(mission_id, principal=principal, ceiling=ceiling, scope=scope, action=action)
        who = getattr(principal, "id", "") or ""
        g = {"action": action, "actor": who, "principal_id": who, "scope": scope, "expires_at": _wall() + self.resume_grant_ttl_s}
        self._resume_grants[mission_id] = g
        self.store.append("ReplayAuthorized", mission_id,
                          {"actor": who, "principal": principal.record(), "scope": scope, "action": action, "expires_at": g["expires_at"],
                           "binding": "sha256:" + _hashlib.sha256(_json.dumps(self._binding_base(self._missions[mission_id], mission_id),
                                                                              sort_keys=True, separators=(",", ":")).encode()).hexdigest()})
        return dict(g)

    def _check_resume_permission(self, mission_id: str, *, principal, ceiling, scope: str, action: str) -> None:
        """The permission-plane half of ``grant_resume``: the principal is authenticated, holds ``evidence.<scope>.<action>`` on
        ``ceiling``, and ``scope`` is the mission's tenant. A refusal is recorded (``ReplayRefused``) and raises; nothing is granted."""
        from ..evidence_query.authz import allowed, perm
        if action not in ("resume", "reexecute"):
            raise ValueError("action must be resume or reexecute")
        if mission_id not in self._missions:
            raise KeyError(mission_id)
        self._require_log_integrity(mission_id, "authorizing a resume")
        who = getattr(principal, "id", "") or ""
        if not self.principal_verifier().verify(principal):
            self.store.append("ReplayRefused", mission_id, {"actor": who, "scope": str(scope)[:64], "action": action,
                                                            "reason": "unauthenticated_principal"})
            raise ResumeNotAuthorized(f"{mission_id}: the principal is not authenticated")
        try:
            ok = allowed(ceiling, principal, perm(scope, action))
        except ValueError:
            ok = False
        # the evidence scope IS the tenant id: a grant for one tenant's scope never resumes another tenant's mission
        mt = str(getattr(self._missions[mission_id], "tenant", "") or "")
        if ok and mt and mt != str(scope):
            self.store.append("ReplayRefused", mission_id, {"actor": who, "scope": str(scope)[:64], "action": action,
                                                            "reason": "scope_tenant_mismatch"})
            raise ResumeNotAuthorized(f"{mission_id}: the scope is not this mission's tenant")
        if not ok:
            self.store.append("ReplayRefused", mission_id, {"actor": who, "scope": str(scope)[:64], "action": action,
                                                            "reason": "not_authorized"})
            raise ResumeNotAuthorized(f"{mission_id}: not authorized to {action}")

    # ── operator resume (POST /missions/<id>/resume) ─────────────────────────
    def resume_mission(self, mission_id: str, *, principal, ceiling, scope: str) -> dict:
        """An authenticated person resumes a mission rebuilt from the log, through ``grant_resume``; returns what happens next.

        In order, under the mission's run lock (so concurrent requests in this process yield one grant and one driver):
          1. a mission that is not rebuilt from the log, or has finished, has nothing to resume (``ResumeNotNeeded``);
          2. a resume grant that is still current makes this a repeat: the owner's authority is read again (as in 4; a refusal
             withdraws the grant), then the same answer, no second grant, nothing driven;
          3. the principal's permission (``evidence.<scope>.resume`` on ``ceiling``, ``scope`` = the mission's tenant) is checked;
          4. the owner's authority for the mission is read again (revoked, expired, a revoked or expired ancestor, the time
             allowance used up, or unreadable: refused, recorded as ``ReplayRefused``, nothing granted or dispatched);
          5. a step the log shows as sent with no recorded outcome, on a runtime that keeps no authority ledger, refuses the resume:
             nothing could hold that step back from being sent again;
          6. the grant is opened (``ReplayAuthorized``, recorded with the principal that asked). A mission waiting for an approval
             stays waiting (the approval is a separate decision, made with approve's own credential), and a PAUSED mission stays
             paused (an operator's hold is lifted only by ``resume``); any other mission is driven once, under the normal gates:
             completed steps are never sent again, and a step sent with no recorded outcome is parked for reconciliation
             (``ReconciliationRequired``), never sent again. If driving fails, the grant is withdrawn
             (``ReplayAuthorizationWithdrawn``) and ``ResumeDriveFailed`` names the steps sent before the failure.

        The grant is not an approval and receipts are evidence, not authorization: every later dispatch re-checks the owner's
        authority, the approval binding and the budget, which counts what the log shows as already done."""
        if mission_id not in self._missions:
            raise KeyError(mission_id)
        terminal = (MissionState.SUCCEEDED, MissionState.FAILED, MissionState.CANCELLED, MissionState.COMPENSATION_FAILED)
        with self._run_lock(mission_id):
            m = self._missions[mission_id]
            if mission_id not in self._reconstructed:
                raise ResumeNotNeeded(f"{mission_id}: the mission is live in this process; it needs no resume authorization")
            if m.state in terminal:
                raise ResumeNotNeeded(f"{mission_id}: the mission is {m.state.value}; there is nothing to resume")
            who = getattr(principal, "id", "") or ""
            g = self._resume_grants.get(mission_id)
            if g is not None and g["expires_at"] >= _wall():
                self._refuse_if_authority_not_current(m, who, scope, withdraw=True)
                return self._resume_report(mission_id, g, granted_now=False)
            self._check_resume_permission(mission_id, principal=principal, ceiling=ceiling, scope=scope, action="resume")
            self._refuse_if_authority_not_current(m, who, scope, withdraw=False)
            plan = self._plans.get(mission_id)
            quiet = {n.id for n in (plan.graph.nodes if plan is not None else []) if not self._sends_as_execution(n)}
            unknown = [n for n in self._steps_without_outcome(mission_id) if n not in quiet]   # a read-only step may simply run again
            if unknown and self.authority is None:
                self.store.append("ReplayRefused", mission_id, {"actor": who, "scope": str(scope)[:64], "action": "resume",
                                                                "reason": "outcome_unknown_without_ledger"})
                raise ResumeNotAuthorized(
                    f"{mission_id}: step(s) {', '.join(unknown)} were sent and have no recorded outcome, and this runtime keeps no "
                    "authority ledger to hold them for reconciliation: resuming would send them again. Check them with the provider")
            g = self.grant_resume(mission_id, principal=principal, ceiling=ceiling, scope=scope, action="resume")
            if self.repo.pending_human(mission_id) or m.state is MissionState.PAUSED:
                return self._resume_report(mission_id, g, granted_now=True)     # held for a person: the grant only makes it decidable
            seen = len(self.store.for_mission(mission_id))
            try:
                self.run(mission_id, principal=principal)
            except Exception as e:
                sent = [ev.payload.get("node_id", "") for ev in list(self.store.for_mission(mission_id))[seen:]
                        if ev.type in ("NodeDispatched", "BranchStarted")]
                # the full exception goes to the server log only: a driver's message can carry connection details
                import logging as _logging  # noqa: PLC0415
                _logging.getLogger(__name__).exception("mission %s: driving it after a resume failed; the resume is withdrawn", mission_id)
                self._withdraw_resume_grant(mission_id, who, f"driving the mission failed: {type(e).__name__}")
                if isinstance(e, LogIntegrityError):           # the mission log refuses: the service answers it as such (409)
                    raise
                said = (f"step(s) {', '.join(sent)} were sent before the failure: a new resume parks any without an outcome for "
                        "reconciliation, it never sends them again" if sent else "nothing was sent")
                raise ResumeDriveFailed(f"{mission_id}: driving the mission failed ({type(e).__name__}); the resume was withdrawn "
                                        f"and can be asked for again; {said}", sent) from e
            return self._resume_report(mission_id, g, granted_now=True)

    def _refuse_if_authority_not_current(self, m: Mission, who: str, scope: str, *, withdraw: bool) -> None:
        denial = self._resume_authority_denial(m)
        if denial is None:
            return
        rule, reason = denial
        self.store.append("ReplayRefused", m.id, {"actor": who, "scope": str(scope)[:64], "action": "resume",
                                                  "reason": f"authority_{rule}"})
        if withdraw:
            self._withdraw_resume_grant(m.id, who, f"authority_{rule}")
        raise ResumeNotAuthorized(f"{m.id}: the owner's authority for this mission is not current ({rule}): {reason}")

    def _withdraw_resume_grant(self, mission_id: str, who: str, reason: str) -> None:
        if self._resume_grants.pop(mission_id, None) is not None:
            self.store.append("ReplayAuthorizationWithdrawn", mission_id, {"actor": who, "reason": reason[:200]})

    def _resume_authority_denial(self, m: Mission) -> "tuple[str, str] | None":
        """Why the owner's authority for this mission is not current right now, or None. Read at the moment of the resume, with no
        counter touched: the envelope is present for this tenant, unrevoked (by key and by tenant epoch), unexpired, its delegation
        chain intact and its time allowance not used up. A runtime without a guard, or (outside production) a mission without an
        envelope, has no owner's authority to read here: each dispatch is still decided by the profile, as before."""
        guard = self.authority
        if guard is None:
            return None
        try:
            key = self._authority_key(m) if (m.tenant or callable(self.authority_key)) else ""
            env = guard.envelopes.get(key) if key else None
            if env is None or (m.tenant and env.tenant != m.tenant):
                return ("no_authority", "no authority is recorded for this mission") if self._production() else None
            now = guard.clock()
            if guard.envelopes.is_revoked(env.mission_id) or env.revocation_epoch < guard.envelopes.epoch(env.tenant):
                return "revoked", "this authority was revoked"
            if not (now < env.expires_at):
                return "expired", "this authority has expired"
            bad = guard.chain_denial(env, now)
            if bad is not None:
                return bad.rule, bad.reason
            if now - env.issued_at > env.budget.wall_clock_s > 0:
                return "wall_clock_exhausted", "the mission's time allowance is used up"
        except (IntegrityError, SelectorError) as e:
            return "integrity", f"the authority store cannot be read safely: {e}"
        return None

    def _resume_report(self, mission_id: str, grant: dict, *, granted_now: bool) -> dict:
        """What a resume did and what happens next, from the log."""
        m = self._missions[mission_id]
        plan = self._plans.get(mission_id)
        status = self.repo.node_status(mission_id)
        nodes = list(plan.graph.nodes) if plan is not None else []
        done = [n.id for n in nodes if status.get(n.id) in _TERMINAL]
        pend = self.repo.pending_human(mission_id)
        recon = self.repo.pending_reconciliation(mission_id)
        unknown = [n for n in self._steps_without_outcome(mission_id) if n not in {r["node_id"] for r in recon}]
        outstanding = [{"node_id": n.id, "capability": n.capability, "status": (status.get(n.id).value if status.get(n.id) else "not_started")}
                       for n in nodes if n.id not in done]
        usd = sum(float(getattr(n.cost, "usd", 0.0) or 0.0) for n in nodes if status.get(n.id) == NodeState.DONE)
        if m.state is MissionState.PAUSED:
            nxt = ("paused by an operator; it stays paused: it continues only through the operator resume control "
                   "(MissionRuntime.resume, the agent gateway's resume action)")
        elif pend:
            nxt = f"waiting for approval of {pend.get('node_id')} ({pend.get('capability')}): POST /missions/{mission_id}/approve"
        elif recon:
            nxt = ("waiting for reconciliation of " + ", ".join(r["node_id"] for r in recon) +
                   f": check each with the provider, then POST /missions/{mission_id}/reconcile")
        elif unknown:
            nxt = ("step(s) " + ", ".join(unknown) + " were sent with no recorded outcome; the next run parks them for reconciliation, "
                   "it never sends them again")
        else:
            nxt = f"the mission is {m.state.value}"
        return {"mission_id": mission_id, "state": m.state.value, "granted_now": granted_now,
                "grant": {"principal_id": grant.get("principal_id", ""), "action": grant.get("action", ""),
                          "scope": grant.get("scope", ""), "expires_at": grant.get("expires_at")},
                "waiting_for_approval": ({"node_id": pend.get("node_id"), "capability": pend.get("capability")} if pend else None),
                "pending_reconciliation": [{"node_id": r["node_id"], "capability": r.get("capability", "")} for r in recon],
                "outcome_unknown": unknown, "completed_steps": done, "outstanding_steps": outstanding,
                "budget": {"usd_planned_for_done_steps": round(usd, 6), "usd_cap": float(getattr(m.budget, "usd", 0.0) or 0.0)},
                "next": nxt}

    LEGACY_UNSCOPED_APPROVAL = "LEGACY_UNSCOPED_APPROVAL"

    def approval_scope(self, mission_id: str, node_id: str) -> str:
        """How well an approval is bound — for replay evidence.

        `SCOPED` if it names the capability it approved, `LEGACY_UNSCOPED_APPROVAL`
        if it predates that, `NONE` if there is no approval. A reader of a
        replayed mission can then see which consents were bound to an
        invocation and which were only bound to a place.
        """
        for e in self.store.for_mission(mission_id):
            if e.type == "ApprovalGranted" and e.payload.get("node_id") == node_id:
                return ("SCOPED" if e.payload.get("capability")
                        else self.LEGACY_UNSCOPED_APPROVAL)
        return "NONE"

    def _signature(self, plan: ExecutionPlan) -> str:
        return "->".join(n.capability for n in plan.graph.nodes)

    def _security_envelope(self, m: Mission) -> str:
        """The mission's security posture folded into the plan fingerprint — but only when it opts into the
        security plane by attaching a ``MissionPolicy``. Returns "" otherwise (fingerprint unchanged, so
        existing sealed plans replay). When present it binds the pinned policy digest, the effective grants,
        and the tenant, so a revoked grant / changed policy cannot EXACT-REPLAY a stale sealed plan.
        (Model identity folds in with Slice-4 model-digest pinning.)"""
        if getattr(m, "policy", None) is None:
            return ""
        parts = [f"policy={m.policy.digest()}"]
        if m.policy_refs:
            parts.append("grants=" + ",".join(sorted(set(m.policy_refs))))
        tenant = getattr(m, "tenant", "") or ""
        if tenant:
            parts.append(f"tenant={tenant}")
        return ";".join(parts)

    def _set_state(self, m: Mission, state: MissionState) -> None:
        if m.state == state and state != MissionState.PLANNING:
            return
        m.state = state
        m.updated_at = now()
        self.store.append("MissionStateChanged", m.id, {"state": state.value})
        if state in (MissionState.SUCCEEDED, MissionState.FAILED, MissionState.COMPENSATION_FAILED, MissionState.CANCELLED):
            self._release_undispatched(m)
        if state in (MissionState.SUCCEEDED, MissionState.FAILED, MissionState.COMPENSATION_FAILED):
            self.lifecycle.dispatch(MissionFinished(mission_id=m.id, state=state.value))
