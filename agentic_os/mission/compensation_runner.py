"""Saga runner: explicit-only compensation with its own request/authorization/receipt/verification events.

``run_saga(rt, mission, plan)`` is what ``MissionRuntime._saga`` delegates to. It never assumes a step is
reversible, never reports a mission as rolled back because a compensating action was *attempted*, and leaves
irreversible steps alone (listed as ``not_reversible``). Enforcement of "the forward step really executed",
"the undo is the registered one" and "the compensation has its own approval" stays in
``Executor.compensate`` (docs/SECURITY_MODEL.md, docs/COMPENSATION.md).

Per attempt ``n`` (counted from the log): idempotency key ``{key}:undo:{n}``, read-back key
``{key}:undo:{n}:verify``. Attempts are capped (``AGENTIC_OS_COMPENSATION_MAX_ATTEMPTS``, default 3); after the
cap only a human ``acknowledge`` resolves the node. A per-(mission,node) lock serialises concurrent callers.
"""
from __future__ import annotations

import threading
import time
from typing import Any

from . import compensation as C
from .approval import inputs_hash
from .control_auth import approver_tokens
from .compensation_policy import FailurePolicy, effective_policy, is_forked
from .types import NodeState
from .verify import is_staged, result_failed

OUTCOME_KEYS = ("compensation_incomplete", "compensation_remaining", "compensated", "compensated_unverified",
                "compensation_acknowledged", "compensation_skipped", "not_reversible", "not_compensated",
                "rolled_back", "failure_policy", "partially_completed", "retained_effects", "incomplete_steps",
                "completed_steps", "recovery_actions", "retained_costs", "default_policy_source", "default_policy_warning",
                "legacy_policy_notice", "compensation_denied", "compensation_state", "step_classification", "residual_effects")
APPROVAL_TTL_S = 3600

SEND_CLAIM_S = 30.0


def _boot_id() -> str:
    """Identifies this boot of the machine: a pid means nothing across a reboot. Linux: the kernel's boot id; macOS: the boot time."""
    global _BOOT
    if _BOOT is None:
        out = ""
        try:
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
                out = fh.read().strip()
        except OSError:
            try:
                import subprocess  # noqa: PLC0415
                from agentic_os._platform.child_env import child_environment  # noqa: PLC0415
                out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5,
                                     env=child_environment()).stdout.strip()
            except Exception:  # noqa: BLE001
                out = ""
        _BOOT = out
    return _BOOT


def _pid_namespace() -> str:
    """Identifies the PID namespace (a container has its own, and often the same hostname as another): a pid is only observable within it."""
    try:
        import os  # noqa: PLC0415
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return ""


_BOOT: "str | None" = None
LIVE_SENDS: set = set()          # send claims whose sender is running in THIS process


class SendClaim:
    """Durable ownership of an undo while it is being sent, kept on its reservation (``send_claim``: owner, host, pid, expiry) and renewed by
    a heartbeat until the sender is done. Recovery in another process acts on an undo only when its sender is provably gone (same host and
    the process is not alive, or its claim has expired): a live send is never recovered, and so never marked uncertain or resent. The same
    rule as the fork driver's claim (``fork_join``)."""

    def __init__(self, rt) -> None:
        import os  # noqa: PLC0415
        import uuid  # noqa: PLC0415
        from .fork_join import _HOST  # noqa: PLC0415
        self.rt, self.host, self.pid = rt, _HOST, os.getpid()
        self.owner = f"{_HOST}:{self.pid}:{uuid.uuid4().hex[:8]}"
        self.lease_id, self._stop, self._thread = "", threading.Event(), None
        LIVE_SENDS.add(self.owner)

    def _body(self, expires: float) -> dict:
        return {"owner": self.owner, "host": self.host, "pid": self.pid, "boot": _boot_id(), "pidns": _pid_namespace(), "expires_at": expires}

    @property
    def meta(self) -> dict:
        return self._body(time.time() + SEND_CLAIM_S)

    def attach(self, lease_id: str) -> None:
        """The reservation exists (it was created carrying the claim): keep the claim alive until ``end``."""
        if not lease_id or self.rt.authority is None:
            return
        self.lease_id = lease_id
        self._thread = threading.Thread(target=self._beat, daemon=True)
        self._thread.start()

    def _beat(self) -> None:
        while not self._stop.wait(SEND_CLAIM_S / 3):
            try:
                self.rt.authority.annotate(self.lease_id, send_claim=self._body(time.time() + SEND_CLAIM_S))
            except Exception:  # noqa: BLE001 - a missed beat only shortens the claim
                pass

    def end(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        LIVE_SENDS.discard(self.owner)
        if self.lease_id and self.rt.authority is not None:
            try:
                self.rt.authority.annotate(self.lease_id, send_claim=self._body(0.0))       # done: nothing is being sent any more
            except Exception:  # noqa: BLE001
                pass


def sender_alive(rt, lease_id: str) -> bool:
    """Is someone sending this undo right now? True only on a claim that is current: its owner runs in this process, or its process is alive on
    this host and the claim has not expired, or it was made on another host and has not expired. No claim (a reservation written by earlier
    code, or none) is not a live sender."""
    import os  # noqa: PLC0415
    from .fork_join import _HOST, _pid_alive  # noqa: PLC0415
    rec = rt.authority.lease(lease_id) if rt.authority is not None and lease_id else None
    claim = ((rec or {}).get("meta") or {}).get("send_claim")
    if not claim:
        return False
    if claim.get("owner") in LIVE_SENDS:
        return True
    if float(claim.get("expires_at", 0)) <= time.time():
        return False
    same_machine = claim.get("host") == _HOST and claim.get("boot", "") == _boot_id() and claim.get("pidns", "") == _pid_namespace()
    if same_machine:
        return claim.get("pid") != os.getpid() and _pid_alive(int(claim.get("pid", -1)))
    return True                    # another host, boot or PID namespace: its pid cannot be observed from here, so it lives until its claim expires


def sends_refusal(rt, lease_id: str) -> str:
    """Would counting this undo's send pass the call limit of the grant that allows it? A CHECK that changes nothing, made before the
    authorization is recorded, so that a refusal is not an attempt (the owner who raises the limit can retry). ``""`` when it would not.
    ``begin_send`` makes the same test atomically with the count."""
    guard = rt.authority
    rec = guard.lease(lease_id) or {}
    calls = {n: d for n, d in (rec.get("deltas") or {}).items() if n.endswith(":calls")}
    if not calls:
        return ""
    try:
        env = guard.envelopes.get(rec["key"])
        used = guard.ledger.used(rec["key"])
        for n, d in calls.items():
            name = f"{n.split(':')[0]}:sends"
            limit = env.grants[int(n.split(":")[0][1:])].max_calls
            if limit is not None and not (used.get(name, 0.0) + d <= limit + 1e-9):
                return "grant_limit"
    except Exception:  # noqa: BLE001
        return "authority_unreadable"
    return ""


_SEND_REFUSALS = {"grant_limit": "the sends already made, which are never refunded, have reached the grant's call limit",
                  "authority_unreadable": "the authority that sizes this undo's call limit could not be read, so nothing was sent"}


def begin_send(rt, lease_id: str) -> str:
    """Mark the undo's reservation DISPATCHED and count the send. Returns "" when the call may go, "lost" when another sender won the mark,
    or ``grant_limit`` when the sends already made (never refunded, however a reservation was returned) have reached the limit of the grant
    that allowed this undo: the mark is then taken back (nothing was sent). The count is ``g<i>:sends`` on the reservation's authority key."""
    guard = rt.authority
    if not guard.dispatch_once(lease_id):
        return "lost"
    rec = guard.lease(lease_id) or {}
    calls = {n: d for n, d in (rec.get("deltas") or {}).items() if n.endswith(":calls")}
    if calls:
        try:
            env = guard.envelopes.get(rec["key"])
            deltas = {f"{n.split(':')[0]}:sends": d for n, d in calls.items()}
            limits = {f"{n.split(':')[0]}:sends": env.grants[int(n.split(":")[0][1:])].max_calls for n in calls}
        except Exception:  # noqa: BLE001 - the limit cannot be read: nothing is sent (fail closed)
            guard.reconcile(lease_id, executed=False)
            return "authority_unreadable"
        if guard.ledger.reserve(rec["key"], deltas, limits) is not None:
            guard.reconcile(lease_id, executed=False)
            return "grant_limit"
    guard.annotate(lease_id, sent_at=time.time())
    return ""


_LOCKS: dict[tuple, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock(mission_id: str, node_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault((mission_id, node_id), threading.Lock())


def _fail_reason(out: Any) -> str:
    """'' when the undo result looks like a real success, else why not."""
    if out is None:
        return "undo returned nothing"
    if isinstance(out, dict) and out.get("undo_error"):
        return f"undo raised: {out['undo_error']}"
    if isinstance(out, dict) and is_staged(out):
        return result_failed(out)[1] or "undo staged (pending approval), not executed"
    failed, why = result_failed(out)
    return why if failed else ""


def _verify(rt, m, node, spec, forward_result, undo_result, attempt, final: "dict | None" = None) -> "tuple[bool | None, str, str]":
    """-> (verified, method, detail). ``final``, when given, receives ``rule`` if the read-back was refused for a reason nothing
    can cure for this step (``runtime.PROBE_FINAL_RULES``): a retry would only send the undo again. Only a declared read-back that returns an explicit ``verified: true``
    PLUS the observed state (``observed``/``digest``) verifies. Anything else is unverified/failed. A bare
    operator ack of the undo is NOT verification. Verify capabilities are trusted code owned by the same
    operator as the forward capability; a handler that lies cannot be detected generically.

    TRUST LIMIT (docs/COMPENSATION.md): `observed`/`digest` are checked for PRESENCE only. They are not
    compared with the logged forward-result digest or a declared expected state, because no capability
    declares one yet; a verify capability that returns `verified: true` with any non-empty observation is
    believed. Treat `rolled_back` as "the operator's own read-back said so", not an independent audit."""
    cs = C.coerce(getattr(spec, "compensation", None)) if spec is not None else None
    if cs is None or not cs.verify:
        return None, "", "compensation declares no `verify` read-back"
    # registry-declared read-only, and covered by the forward step's dispatch-time grants, allowed_capabilities and binding;
    # a refusal is recorded (ExecutionAuthorityRefused, phase verify) and is never read as verified
    refusal = rt._probe_refusal(m, node, cs.verify, "verify")
    if refusal is not None:
        _mark_final(final, refusal)
        return False, "readback", f"verify '{cs.verify}' refused ({refusal.rule}): {refusal.reason}"
    vcap = rt.registry.get(cs.verify)
    try:
        out = rt._executor_for(m).client.invoke(
            vcap.operator or node.operator, cs.verify,
            {"verify_undo_of": node.capability, "result": forward_result, "undo_result": undo_result,
             "_node": f"{node.id}:undo:verify", "_mission": m.id},
            f"{node.idempotency_key}:undo:{attempt}:verify")
    except Exception as e:  # noqa: BLE001
        return False, "readback", f"read-back raised: {e}"
    bad = _fail_reason(out)
    if bad:
        return False, "readback", bad
    if not isinstance(out, dict) or out.get("verified") is not True:
        return False, "readback", "read-back did not return an explicit `verified: true`"
    if not (out.get("observed") not in (None, "", [], {}) or out.get("digest")):
        return False, "readback", "read-back did not echo the observed state (`observed` or `digest`)"
    return True, "readback", ""


def _mark_final(final: "dict | None", refusal) -> None:
    from .runtime import PROBE_FINAL_RULES  # noqa: PLC0415
    if final is not None and refusal.rule in PROBE_FINAL_RULES:
        final["rule"] = refusal.rule


def _final_note(final: dict) -> dict:
    """The payload fields that mark a compensation failure or skip no retry can cure (see ``intervene``)."""
    return {"final": final["rule"]} if final.get("rule") else {}


def _check_preconditions(rt, m, node, spec, forward_result, attempt, phase, final: "dict | None" = None) -> str:
    """'' when the declared ``compensation.preconditions`` read-back says reversing is safe NOW, else why not. ``final`` as
    for ``_verify``.
    Fail closed: an unregistered / side-effecting / raising / unstaged / non-explicit check is "not safe". A
    capability that declares no precondition is not evaluated here (``full_declaration_problems`` demands one
    of every compensatable action an owner wants guarded)."""
    cs = C.coerce(getattr(spec, "compensation", None)) if spec is not None else None
    if cs is None or not cs.preconditions:
        return ""
    # the same check as a verify read-back (phase preconditions); a refusal is recorded and the effect is retained
    refusal = rt._probe_refusal(m, node, cs.preconditions, "preconditions")
    if refusal is not None:
        _mark_final(final, refusal)
        return f"precondition_unevaluable: '{cs.preconditions}' refused ({refusal.rule}): {refusal.reason}"
    pcap = rt.registry.get(cs.preconditions)
    client = rt._executor_for(m).client
    args = (pcap.operator or node.operator, cs.preconditions,
            {"precondition_for_undo_of": node.capability, "undo": node.undo, "result": forward_result,
             "_node": f"{node.id}:undo:precondition", "_mission": m.id},
            f"{node.idempotency_key}:undo:{attempt}:precondition:{phase}")
    box: dict = {}

    def _call() -> None:
        try:
            box["out"] = client.invoke(*args)
        except Exception as e:  # noqa: BLE001
            box["err"] = e

    th = threading.Thread(target=_call, daemon=True)
    th.start()
    th.join(C.precondition_timeout_s())
    if th.is_alive():          # a hung read-back must not hang the saga: fail CLOSED (effect retained)
        return f"precondition_unevaluable: check timed out after {C.precondition_timeout_s():g}s"
    if "err" in box:
        return f"precondition_unevaluable: check raised: {box['err']}"
    out = box.get("out")
    bad = _fail_reason(out)
    if bad:
        return f"precondition_unevaluable: {bad}"
    if not isinstance(out, dict) or out.get("holds") is not True:
        why = out.get("reason") if isinstance(out, dict) else ""
        return f"precondition_not_met: {why or 'the check did not return an explicit `holds: true`'}"
    return ""


def _policy_allows(policy, spec) -> bool:
    """May this completed action be considered for compensation under ``policy``? COMPENSATE_DECLARED: any declared
    undo. PRESERVE_ONLY: ONLY a capability that declares ``disposition=CLEANUP`` (a temporary resource; coerce()
    guarantees it also declares preconditions + an authorization policy). Everything else is preserved."""
    if policy is FailurePolicy.COMPENSATE_DECLARED:
        return True
    return policy is FailurePolicy.PRESERVE_ONLY and spec is not None and C.is_cleanup(spec)


LEGACY_NOTICE = ("this mission was created before kernel templates defaulted to PRESERVE_ONLY: its frozen default is "
                 "COMPENSATE_DECLARED, so a failure still auto-reverses declared undos (each still needs its own "
                 "authorization). Set AGENTIC_OS_RERESOLVE_LEGACY_POLICY=1 to re-resolve it to the current default.")


def _legacy_notice(rt, m, policy) -> bool:
    """One-time EVENT (not a behaviour change) for an in-flight mission frozen under the pre-PRESERVE_ONLY default."""
    from .compensation_policy import is_legacy_frozen  # noqa: PLC0415
    if not (is_legacy_frozen(m) and policy is FailurePolicy.COMPENSATE_DECLARED):
        return False
    if not any(e.type == "LegacyFailurePolicyNotice" for e in rt.store.for_mission(m.id)):
        rt.store.append("LegacyFailurePolicyNotice", m.id, {"template": m.template, "frozen_default": "COMPENSATE_DECLARED",
                                                             "notice": LEGACY_NOTICE})
    return True


def maybe_reresolve_legacy(rt, m) -> bool:
    """Operator opt-in (``AGENTIC_OS_RERESOLVE_LEGACY_POLICY=1``) for an in-flight pre-PRESERVE_ONLY mission: re-resolve its
    frozen default to today's. The decision is RECORDED as a ``DefaultPolicyReresolved`` event and re-applied by
    ``rehydrate``, so replay is deterministic and does not depend on the flag being set later. Only a legacy
    COMPENSATE_DECLARED default is touched and only toward the template default (it can never widen)."""
    import os  # noqa: PLC0415
    from .compensation_policy import ENV_RERESOLVE_LEGACY, is_legacy_frozen, resolve_default  # noqa: PLC0415
    if os.environ.get(ENV_RERESOLVE_LEGACY, "").strip().lower() not in ("1", "true", "yes") or not is_legacy_frozen(m):
        return False
    from .templates import TEMPLATE_FAILURE_POLICY  # noqa: PLC0415
    to = TEMPLATE_FAILURE_POLICY.get(m.template or "", "HALT_AND_REPORT")
    rt.store.append("DefaultPolicyReresolved", m.id, {"template": m.template, "from": m.default_failure_policy,
                                                       "to": to, "source": "AGENTIC_OS_RERESOLVE_LEGACY_POLICY"})
    m.default_failure_policy, m.default_policy_source = to, "reresolved"
    return True


def run_saga(rt, m, plan, authorizer=None, policy_override=None, only_node=None) -> None:
    """``authorizer`` (None = the automatic authority: the owner's ``compensate:`` grants, or the test policy) decides, per node and at
    the moment its undo is about to run, whether that undo may run. ``MissionRuntime.compensate`` passes an operator authorizer plus
    ``policy_override`` (an explicit operator action is not limited by the mission's failure policy) and optionally one ``only_node``."""
    store = rt.store
    rt._require_log_integrity(m.id, "compensation")          # an undo is a side effect decided from the log
    maybe_reresolve_legacy(rt, m)
    status = rt.repo.node_status(m.id)
    policy = policy_override or effective_policy(m, forked=is_forked(plan))
    forward_caps = {n.capability for n in plan.graph.nodes}
    _legacy_notice(rt, m, policy)
    if policy in (FailurePolicy.COMPENSATE_DECLARED, FailurePolicy.PRESERVE_ONLY):
        for node in reversed(plan.graph.nodes):
            if status.get(node.id) != NodeState.DONE or not node.side_effecting or not node.undo:
                continue
            if only_node is not None and node.id != only_node:
                continue
            if not _policy_allows(policy, rt.registry.get(node.capability)):
                continue
            with _lock(m.id, node.id):
                _compensate_node(rt, m, node, policy, forward_caps, authorizer)
    settle(rt, m, plan)


def _compensate_node(rt, m, node, policy, forward_caps, authorizer=None) -> None:
    claim = SendClaim(rt)                       # who sends this undo, on its reservation, until it is done
    try:
        _compensate_node_body(rt, m, node, policy, forward_caps, authorizer, claim)
    finally:
        claim.end()


def _compensate_node_body(rt, m, node, policy, forward_caps, authorizer, claim) -> None:
    store = rt.store
    st = C.fold_compensation(store.for_mission(m.id)).get(node.id)
    if st and st["status"] in ("compensated", "executed_unverified", "acknowledged"):
        _close_reservation(rt, f"{m.id}:{node.id}:undo:a{st['attempt']}", "executed")     # recorded, then stopped before the settle
        return                                               # compensate once: never a second time
    spec = rt.registry.get(node.capability)
    if C.is_preserved(spec):
        return                                               # PER-ACTION: this effect survives a failed workflow
    pending_approval = bool(st and st["status"] == "approval_required")
    if st and st["status"] == "authorized":
        if not sender_alive(rt, f"{m.id}:{node.id}:undo:a{st['attempt']}"):       # an undo another process is sending is not "stopped"
            _record_uncertain(rt, m, node.id, node.capability, node.undo, node.idempotency_key, st["attempt"])
        return
    if st and st.get("uncertain") and not _retry_asked(store.for_mission(m.id), node.id):
        return                                               # only a person's explicit retry sends an uncertain undo again
    if st and st["status"] in ("failed", "skipped", "denied") and st.get("final"):
        return                                               # a refusal nothing can cure: only a human acknowledge clears it (nothing is recorded again)
    if st and st["status"] in ("failed", "skipped") and st["attempts"] >= C.max_attempts():
        return                                               # exhausted: only a human acknowledge clears it
    if pending_approval and not st.get("approval"):
        return                                               # parked, still waiting for the human
    rt._require_log_integrity(m.id, f"compensating {node.capability}")       # again, just before this step's undo
    if st and st["status"] == "failed" and st.get("executed"):
        _reverify(rt, m, node, spec, st)                     # the undo ran; only its read-back failed: read again, never undo again
        return
    # Compensation is its own authority, read NOW (not inherited from the forward step): denied means nothing runs, and the
    # denial and the effect that therefore remains are on the record. Nobody's retry or approval replaces it.
    approved = bool(pending_approval and st.get("approval"))
    # the undo is a side effect: it may use only the authority its forward step was dispatched under (the grants recorded
    # with that dispatch), held to allowed_capabilities, the binding and the approval gates read now (_undo_refusal). An undo
    # naming no registered capability is never invoked: refused (undo_unregistered), recorded, and left to a person.
    refusal = rt._undo_refusal(m, node)
    if refusal is not None:
        from .runtime import UNDO_FINAL_RULES  # noqa: PLC0415
        if refusal.rule == "undo_unregistered":
            store.append(C.EV_UNDECLARED_TARGET, m.id, {
                "node_id": node.id, "capability": node.capability, "undo": node.undo,
                "warning": f"declared undo '{node.undo}' is not a registered capability; it is never invoked "
                           "(see docs/COMPENSATION.md)"})
        _deny(store, m, node, st, refusal, final=refusal.rule in UNDO_FINAL_RULES)
        return
    decision, basis = rt._compensation_authority(m, node, authorizer, approved=approved)
    if not decision.allowed:
        _deny(store, m, node, st, decision)
        return
    resumed = bool(st and st["status"] == "requested")       # requested, then the process stopped before anything was authorized
    attempt = st["attempt"] if (pending_approval or resumed) else (st["attempts"] + 1 if st else 1)
    if resumed:
        lease_id0 = f"{m.id}:{node.id}:undo:a{attempt}"
        if sender_alive(rt, lease_id0):
            return
        rec0 = rt.authority.lease(lease_id0) if rt.authority is not None else None
        if rec0 is not None and rec0["state"] != "released" and not _release_unsent(rt, lease_id0):
            return                                           # not returned (another process dispatched it meanwhile): left to recovery
    key = f"{node.idempotency_key}:undo:{attempt}"
    cs = C.coerce(getattr(spec, "compensation", None)) if spec is not None else None
    base = {"node_id": node.id, "capability": node.capability, "undo": node.undo, "idempotency_key": key,
            "attempt": attempt}
    ev: dict = {}
    try:
        ev = rt._compensation_evidence(m.id, node.id) or {}
    except Exception:  # noqa: BLE001
        pass
    requires = bool(rt._compensation_requires_approval(node.capability)) if cs is not None else False
    if not pending_approval:
        if not resumed:
            store.append(C.EV_REQUESTED, m.id, {**base, "policy": policy.value, "sequenced": True,
                                                "reversibility": C.Reversibility.REVERSIBLE_EXPLICIT.value})
        if node.undo != node.capability and node.undo not in forward_caps:
            # evaluate the declared compensation against CURRENT conditions BEFORE asking anyone to approve it
            final: dict = {}
            why = _check_preconditions(rt, m, node, spec, ev.get("result"), attempt, "plan", final)
            if why:
                store.append(C.EV_SKIPPED, m.id, {**base, "reason": why, **_final_note(final)})
                return                                       # NOT executed: the effect is retained and reported
        if requires and ev.get("executed") and node.undo != node.capability and node.undo not in forward_caps:
            inputs = C.undo_inputs(node, m.id, ev.get("result"))
            store.append(C.EV_APPROVAL_REQUIRED, m.id, {
                **base, "inputs_sha256": inputs_hash(inputs), "undo_inputs": inputs["result"],
                "cleanup": C.is_cleanup(spec),
                "message": (f"approve CLEANUP of temporary resource {node.id}: run '{node.undo}' with exactly these "
                            "inputs (the rest of the workflow's effects are preserved)") if C.is_cleanup(spec) else
                           f"approve compensation of {node.id}: run '{node.undo}' with exactly these inputs"})
            return                                           # PARK: needs its own human approval
    approval = st.get("approval") if pending_approval else None
    if pending_approval and node.undo not in forward_caps:
        # the world may have changed while the approval was pending: re-check right before executing
        final = {}
        why = _check_preconditions(rt, m, node, spec, ev.get("result"), attempt, "exec", final)
        if why:
            store.append(C.EV_SKIPPED, m.id, {**base, "reason": why, **_final_note(final)})
            return
    registered = rt._registered_undo(node.capability)
    lease_id = ""
    not_applied = False
    if node.undo in forward_caps:
        out, reason = {"compensation_skipped": True, "undo_error": "compensation_target_is_forward_action"}, \
            f"compensation_target_is_forward_action: '{node.undo}' is also a forward action of this plan"
    else:
        if ev.get("executed") and registered == node.undo and (not requires or approval):
            # at dispatch: current authority again, and a reservation of the counters, as for a forward step
            lease_id, refusal = rt._reserve_compensation(m, node, attempt, approved=bool(approval), claim=claim.meta)
            if refusal is not None:
                _deny(store, m, node, C.fold_compensation(store.for_mission(m.id)).get(node.id), refusal)
                return
            claim.attach(lease_id)
            refused = sends_refusal(rt, lease_id) if lease_id else ""
            if refused:                                      # a check before anything is authorized: nothing is held, and no attempt is used
                from .authority import Decision, Verdict  # noqa: PLC0415
                _release_unsent(rt, lease_id)
                _deny(store, m, node, C.fold_compensation(store.for_mission(m.id)).get(node.id), Decision(Verdict.DENY, refused, _SEND_REFUSALS[refused]))
                return
            store.append(C.EV_AUTHORIZED, m.id, {
                **base, "basis": "own_human_approval" if requires else "evidence_bound_marker",
                "authority_basis": basis, "forward_executed": True, "forward_approved": bool(ev.get("approved")),
                "requires_approval": requires, "registered_undo": registered,
                "approved_by": (approval or {}).get("approver"), **({"lease_id": lease_id} if lease_id else {}),
                **({"operator": f"operator:{authorizer.principal.id}"} if getattr(authorizer, "principal", None) is not None else {})})
            began = begin_send(rt, lease_id) if lease_id else ""
            if began == "lost":
                reason = "outcome_unknown: this attempt of the compensating action was already dispatched"
                store.append(C.EV_FAILED, m.id, {**base, "reason": reason, "result": None, "uncertain": True})
                store.append("NodeCompensationFailed", m.id, {"node_id": node.id, "undo": node.undo, "reason": reason, "result": None})
                return
            if began:
                from .authority import Decision, Verdict  # noqa: PLC0415
                _deny(store, m, node, C.fold_compensation(store.for_mission(m.id)).get(node.id), Decision(
                    Verdict.DENY, began, _SEND_REFUSALS[began]))
                return
        elif rt.authority is not None and ev.get("executed") and registered == node.undo:
            return                                           # an approval-gated undo without its approval is not sent
        reason, out = "", None
        try:
            out = rt._executor_for(m).compensate(node, mission_id=m.id, attempt=attempt, approval=approval)
        except Exception as e:  # noqa: BLE001 — best effort; never raise past the caller
            out, reason = {"undo_error": str(e)}, f"undo raised: {e}"
        reason = reason or _fail_reason(out)
        not_applied = isinstance(out, dict) and out.get("not_applied") is True     # the operator says the undo changed nothing
    final = {}
    sent_nothing = not_applied or (isinstance(out, dict) and (bool(out.get("compensation_skipped")) or is_staged(out)))
    if not reason:
        store.append(C.EV_EXECUTED, m.id, {**base, "receipt": C.receipt_for(node.id, node.undo, key, out),
                                           "result": out})
        _close_reservation(rt, lease_id, "executed")          # recorded first, settled second
        verified, method, detail = _verify(rt, m, node, spec, ev.get("result"), out, attempt, final)
        if verified is True:
            store.append(C.EV_VERIFIED, m.id, {**base, "method": method})
            store.append("NodeCompensated", m.id, {"node_id": node.id, "undo": node.undo, "result": out,
                                                   "verification": method})
            return
        if verified is None:
            return                                           # executed, UNVERIFIED: not reported as compensated
        reason = f"verification_failed: {detail}"
    store.append(C.EV_FAILED, m.id, {**base, "reason": reason, "result": out, **_final_note(final)})
    _close_reservation(rt, lease_id, "not_sent" if sent_nothing else "unknown")      # no-op once settled
    # legacy event kept: explain()/needs-you/old consumers read it
    store.append("NodeCompensationFailed", m.id, {"node_id": node.id, "undo": node.undo, "reason": reason,
                                                  "result": out})


def _reverify(rt, m, node, spec, st) -> None:
    """A person's retry of a compensation whose undo executed and whose read-back failed (``CompensationExecuted``, then
    ``CompensationFailed``): only the read-back runs again, under the same attempt. The undo is never sent a second time."""
    store, attempt = rt.store, st["attempt"]
    base = {"node_id": node.id, "capability": node.capability, "undo": node.undo,
            "idempotency_key": f"{node.idempotency_key}:undo:{attempt}", "attempt": attempt, "reverify": True}
    try:
        ev = rt._compensation_evidence(m.id, node.id) or {}
    except Exception:  # noqa: BLE001
        ev = {}
    final: dict = {}
    verified, method, detail = _verify(rt, m, node, spec, ev.get("result"), st.get("result"), attempt, final)
    if verified is True:
        store.append(C.EV_VERIFIED, m.id, {**base, "method": method})
        store.append("NodeCompensated", m.id, {"node_id": node.id, "undo": node.undo, "result": st.get("result"),
                                               "verification": method})
        return
    reason = f"verification_failed: {detail}"
    store.append(C.EV_FAILED, m.id, {**base, "reason": reason, "result": st.get("result"), **_final_note(final)})
    store.append("NodeCompensationFailed", m.id, {"node_id": node.id, "undo": node.undo, "reason": reason, "result": st.get("result")})


def _deny(store, m, node, st, decision, final: bool = False) -> None:
    """``final``: an undo refusal no retry can cure (``runtime.UNDO_FINAL_RULES``, from ``_undo_refusal``): a person may only
    acknowledge it."""
    why = f"{decision.rule}: {decision.reason}".strip(": ")
    if not (st and st["status"] == "denied" and st.get("reason") == why):          # a repeated saga does not repeat the record
        store.append(C.EV_DENIED, m.id, {**({"final": decision.rule} if final else {}),
                                         "node_id": node.id, "capability": node.capability, "undo": node.undo,
                                         "rule": decision.rule, "reason": decision.reason, "phase": "compensate",
                                         "effect_remains": True, "envelope_digest": decision.envelope_digest})


def _close_reservation(rt, lease_id: str, outcome: str) -> None:
    """An undo's reservation after its call: ``executed`` settles it, ``not_sent`` returns it, anything else keeps it counted."""
    guard = rt.authority
    if guard is None or not lease_id:
        return
    rec = guard.lease(lease_id)
    if rec is None or rec["state"] not in ("dispatched", "unknown"):
        return
    if outcome == "executed":
        guard.settle(lease_id)
    elif outcome == "not_sent":
        if guard.reconcile(lease_id, executed=False):
            _uncount_send(rt, rec)            # the operator says nothing was applied (or it staged / skipped): that call is not an actual send
    else:
        guard.unknown(lease_id)


def _uncount_send(rt, rec: dict) -> None:
    """Take back the send count of a call that is known to have changed nothing (``not_applied``, a staged or skipped result). A call that may
    have taken effect is never taken back."""
    calls = {n: d for n, d in (rec.get("deltas") or {}).items() if n.endswith(":calls")}
    if calls:
        rt.authority.ledger.release(rec["key"], {f"{n.split(':')[0]}:sends": d for n, d in calls.items()})


def _release_unsent(rt, lease_id: str) -> bool:
    """Return the reservation of an undo that was never dispatched (the ledger's DISPATCHED mark is taken just before the call, so
    a reservation still RESERVED proves nothing was sent). True when there was one."""
    guard = rt.authority
    rec = guard.lease(lease_id) if guard is not None and lease_id else None
    if rec is None or rec["state"] != "reserved":
        return False
    return bool(guard.release(lease_id))             # False when another process dispatched it between the read and the release


def _record_uncertain(rt, m, node_id: str, capability: str, undo: str, idempotency_key: str, attempt: int) -> None:
    """The undo was authorized and nothing says what became of it (the process stopped around the call): it may have run. It is not
    sent again on its own; it is recorded as uncertain and waits for a person (retry, or acknowledge). When the ledger shows it was
    never dispatched, nothing was sent: the reservation is returned and the attempt is recorded as an ordinary failure, which the
    next saga may retry."""
    if _release_unsent(rt, f"{m.id}:{node_id}:undo:a{attempt}"):
        reason = "not_sent: the process stopped before the compensating action was dispatched"
        rt.store.append(C.EV_FAILED, m.id, {"node_id": node_id, "capability": capability, "undo": undo, "attempt": attempt,
                                            "idempotency_key": f"{idempotency_key}:undo:{attempt}", "reason": reason, "result": None})
        rt.store.append("NodeCompensationFailed", m.id, {"node_id": node_id, "undo": undo, "reason": reason, "result": None})
        return
    reason = "outcome_unknown: the compensating action may have been sent and no result was recorded"
    rt.store.append(C.EV_FAILED, m.id, {"node_id": node_id, "capability": capability, "undo": undo, "attempt": attempt,
                                        "idempotency_key": f"{idempotency_key}:undo:{attempt}", "reason": reason, "result": None,
                                        "uncertain": True})
    _close_reservation(rt, f"{m.id}:{node_id}:undo:a{attempt}", "unknown")
    rt.store.append("NodeCompensationFailed", m.id, {"node_id": node_id, "undo": undo, "reason": reason, "result": None})


def recover_unfinished(rt, m, plan) -> bool:
    """What a stopped process left of an undo, resolved so that a person can act on it. Called at the start of a run, of a person's
    intervention and of an operator ``compensate()``:

    * authorized, no result: recorded uncertain (it may have been sent), or, when the ledger shows it was never dispatched, as a failure
      that sent nothing, with its reservation returned;
    * requested, never authorized: nothing was sent; recorded as a failure that sent nothing, its reservation (if one was taken) returned;
    * executed and recorded, reservation still open: settled.

    One that is being sent right now (its lock is held) is left alone. True when anything was recorded as undecided."""
    found = False
    nodes = {n.id: n for n in plan.graph.nodes}
    for node_id, st in C.fold_compensation(rt.store.for_mission(m.id)).items():
        if st["status"] in ("compensated", "executed_unverified"):
            _close_reservation(rt, f"{m.id}:{node_id}:undo:a{st['attempt']}", "executed")      # recorded, then stopped before the settle
            continue
        if st["status"] not in ("authorized", "requested"):
            continue
        lock = _lock(m.id, node_id)
        if not lock.acquire(blocking=False):
            continue
        try:
            lease_id = f"{m.id}:{node_id}:undo:a{st['attempt']}"
            if sender_alive(rt, lease_id):
                continue                                 # another process is sending it right now: a live send is never recovered
            node = nodes.get(node_id)
            key = getattr(node, "idempotency_key", "") or ""
            rec = rt.authority.lease(lease_id) if rt.authority is not None else None
            # A request an earlier version wrote for an uncommitted AOS-DD effect went on to send with no authorization record between, so
            # "requested" does not prove nothing was sent for it: it is treated as uncertain.
            may_have_sent = st["status"] == "authorized" or (st.get("uncommitted") and not st.get("sequenced")) \
                or (rec is not None and rec["state"] in ("dispatched", "unknown"))
            if may_have_sent:
                _record_uncertain(rt, m, node_id, st.get("capability") or "", st.get("undo") or "", key, st["attempt"])
            elif not _release_unsent(rt, lease_id) and rec is not None and rec["state"] == "reserved":
                continue                                 # not released: another process took it meanwhile; left alone
            else:
                reason = "not_sent: the process stopped before the compensating action was authorized"
                rt.store.append(C.EV_FAILED, m.id, {"node_id": node_id, "capability": st.get("capability") or "", "undo": st.get("undo") or "",
                                                    "attempt": st["attempt"], "idempotency_key": f"{key}:undo:{st['attempt']}",
                                                    "reason": reason, "result": None})
                rt.store.append("NodeCompensationFailed", m.id, {"node_id": node_id, "undo": st.get("undo") or "", "reason": reason, "result": None})
            found = True
        finally:
            lock.release()
    if found:
        settle(rt, m, plan)
    return found


record_unrecorded = recover_unfinished


def _retry_asked(events, node_id: str) -> bool:
    """Did a person ask for this node's undo again AFTER it was last recorded uncertain?"""
    asked = False
    for e in events:
        p = e.payload
        if e.type == C.EV_FAILED and p.get("node_id") == node_id and p.get("uncertain"):
            asked = False
        elif e.type == "CompensationRetryRequested" and node_id in (p.get("node_ids") or []):
            asked = True
        elif e.type == "CompensationOperatorRequested" and p.get("node_id") in (None, node_id):
            asked = True
    return asked


# ── outcome: ONE function used live (settle) and on rehydrate, so replay equals the live outcome ─────────────
def _compensation_state(s: dict, denied: list, remaining: list) -> str:
    """none | complete | partial | denied | incomplete. ``denied``: nothing was undone because no authority allowed it;
    ``partial``: some undone and verified, some not; ``incomplete``: attempted, nothing verified undone."""
    done = list(s["compensated"])
    outstanding = bool(remaining or denied or s["compensated_unverified"] or s["compensation_acknowledged"] or s["compensation_skipped"])
    if not done and not outstanding:
        return "none"
    if done and not outstanding:
        return "complete"
    if denied and not done:
        return "denied"
    return "partial" if done else "incomplete"


REVERSIBLE, COMPENSATED, UNCERTAIN = "reversible", "compensated", "irreversible-uncertain"


def classify_steps(rt, m, plan, status, folded) -> "tuple[list[dict], list[dict]]":
    """Per applied (side-effecting, DONE) step: ``reversible`` (an undo is declared and none was run), ``compensated`` (the undo ran
    AND was verified) or ``irreversible-uncertain`` (no undo, or the undo failed, was denied, skipped, awaits approval or was not
    verified: the forward effect may well still be there), with its ``residual_effects``: what the capability declares, what the
    undo reported, and, for a compensation not verified by an independent read-back, an ``unverified`` entry. Returns
    ``(steps, residuals)``; ``residuals`` is every residual of every step, tagged with its node and capability."""
    steps: list[dict] = []
    residuals: list[dict] = []
    applied = [(n.id, n.capability, n.undo) for n in plan.graph.nodes
               if status.get(n.id) in (NodeState.DONE, NodeState.COMPENSATED) and n.side_effecting]      # done, or done and since undone
    in_plan = {n.id for n in plan.graph.nodes}
    # a fork branch is not a plan node; once a compensation was recorded for it, it is an applied step too
    applied += [(nid, st.get("capability") or "", st.get("undo") or "") for nid, st in sorted(folded.items()) if nid not in in_plan]
    # a superseded executor's late answer (StaleResultRecorded) is a POSSIBLE DUPLICATE EFFECT the log cannot tie to a recorded step result
    stale = {}
    for e in rt.store.for_mission(m.id):
        if e.type == "StaleResultRecorded" and e.payload.get("node_id"):
            stale.setdefault(e.payload["node_id"], e.payload)
    seen = {a[0] for a in applied}
    applied += [(n.id, n.capability, n.undo) for n in plan.graph.nodes if n.id in stale and n.id not in seen and n.side_effecting]
    for nid, capability, undo in applied:
        spec = rt.registry.get(capability) if capability else None
        cs = C.coerce(getattr(spec, "compensation", None)) if spec is not None else None
        st = folded.get(nid)
        res: list[dict] = []
        verification = ""
        if not undo:
            cls, comp, why = UNCERTAIN, "none_declared", "no compensation is declared for this step"
            res.append({"effect": "the step's effect remains: it has no declared undo", "kind": "retained", "source": "classification"})
        elif not st:
            cls, comp, why = REVERSIBLE, "not_attempted", "an undo is declared and none has been run"
        elif st["status"] == "compensated":
            cls, comp, why = COMPENSATED, "compensated", ""
            verification = st.get("method") or ""
            res += [{"effect": x, "kind": "residual", "source": "declared"} for x in (cs.residual_effects if cs is not None else [])]
            res += C.residuals_of(st.get("result"))
            if verification != "readback":
                res.append({"effect": "the undo was verified manually, not by an independent read-back", "kind": "unverified", "source": "classification"})
        else:
            comp = st["status"]
            cls, why = UNCERTAIN, st.get("reason") or st.get("ack_reason") or ""
            kind = "unverified" if comp == "executed_unverified" else "retained"
            res.append({"effect": ("the undo ran but nothing proved the effect is gone" if kind == "unverified"
                                   else f"the step's effect remains: compensation {comp}" + (f" ({why})" if why else "")),
                        "kind": kind, "source": "classification"})
        if nid in stale:
            cls = UNCERTAIN
            why = why or "a superseded executor's answer arrived"
            res.append({"effect": "possible duplicate effect: a superseded executor's answer arrived for this step (StaleResultRecorded); the application may hold a second record",
                        "kind": "possible_duplicate", "source": "stale_result"})
        steps.append({"node_id": nid, "capability": capability, "classification": cls, "compensation": comp,
                      "verification": verification, "reason": why, "residual_effects": res})
        residuals += [{"node_id": nid, "capability": capability, **r} for r in res]
    return steps, residuals


def _note(spec) -> str:
    return C.irreversible_note(spec) if spec is not None else ""


def _policy_source(m) -> str:
    if getattr(m, "failure_policy", ""):
        return "mission"
    return getattr(m, "default_policy_source", "") or "legacy_frozen"


def compute_outcome(rt, m, plan) -> dict:
    status = rt.repo.node_status(m.id)
    events = rt.store.for_mission(m.id)
    folded = C.fold_compensation(events)
    s = C.summarize(folded)
    policy = effective_policy(m, forked=is_forked(plan))
    not_reversible: list[dict] = []
    not_compensated: list[str] = []
    retained: list[dict] = []       # EVERY consequential effect that is still in place, with why
    for node in reversed(plan.graph.nodes):
        if status.get(node.id) != NodeState.DONE or not node.side_effecting:
            continue
        spec = rt.registry.get(node.capability)
        preserved = C.is_preserved(spec)
        st = folded.get(node.id, {})
        if not node.undo:
            cls = C.reversibility_of(spec) if spec is not None else C.Reversibility.UNKNOWN
            if cls is C.Reversibility.NOT_APPLICABLE:
                cls = C.Reversibility.UNKNOWN
            if getattr(node, "irreversible", False):
                cls = C.Reversibility.IRREVERSIBLE
            entry = {"node_id": node.id, "capability": node.capability, "reversibility": cls.value}
            if preserved:
                entry["disposition"] = C.PRESERVE
            not_reversible.append(entry)
            retained.append({"node_id": node.id, "capability": node.capability,
                             "reason": "preserved_by_declaration" if preserved else
                             ("irreversible" if cls is C.Reversibility.IRREVERSIBLE else "undeclared_reversibility"),
                             "detail": _note(spec)})
            continue
        # REPLAY: what actually happened is in the log. A node with a compensation record is reported from that record
        # whatever the CURRENT policy resolves to (an old log's real compensation must not read as `left_by_policy`).
        if preserved or (not st and not _policy_allows(policy, spec)):
            not_compensated.append(node.id)
            retained.append({"node_id": node.id, "capability": node.capability,
                             "reason": "preserved_by_declaration" if preserved else "left_by_policy",
                             "detail": _note(spec) or policy.value})
            continue
        if not st:
            # eligible (declares an undo, policy compensates) but NO compensation record exists (truncated log,
            # saga not run, cancelled mission): the effect remains and must never read as rolled back
            not_compensated.append(node.id)
            retained.append({"node_id": node.id, "capability": node.capability, "reason": "not_yet_compensated",
                             "detail": "eligible for compensation but no compensation was recorded"})
            continue
        reason = {"skipped": "precondition_not_met", "failed": "compensation_failed", "denied": "compensation_not_authorized",
                  "approval_required": "awaiting_compensation_approval",
                  "executed_unverified": "compensation_unverified", "acknowledged": "acknowledged"}.get(
                      st.get("status", ""))
        if reason:
            retained.append({"node_id": node.id, "capability": node.capability, "reason": reason,
                             "detail": st.get("reason") or st.get("ack_reason") or ""})
    denied = sorted(s.get("compensation_denied", {}))
    remaining = list(s["compensation_failed"]) + [n for n in denied if n not in s["compensation_failed"]]
    # an exhausted (max attempts) failure is still "remaining": only an acknowledge clears it
    out: dict = {"failure_policy": policy.value, "default_policy_source": _policy_source(m),
                 "compensated": s["compensated"],
                 "compensated_unverified": s["compensated_unverified"],
                 "compensation_acknowledged": s["compensation_acknowledged"],
                 "compensation_denied": denied, "compensation_state": _compensation_state(s, denied, remaining),
                 "not_reversible": not_reversible, "not_compensated": not_compensated}
    if getattr(m, "default_policy_warning", "") and not getattr(m, "failure_policy", ""):
        out["default_policy_warning"] = m.default_policy_warning
    from .compensation_policy import is_legacy_frozen  # noqa: PLC0415
    if is_legacy_frozen(m) and policy is FailurePolicy.COMPENSATE_DECLARED:
        out["legacy_policy_notice"] = LEGACY_NOTICE
    if s["compensation_skipped"]:
        out["compensation_skipped"] = dict(s["compensation_skipped"])
    if remaining:
        out.update(compensation_incomplete=True, compensation_remaining=remaining)
    # the workflow did not complete: which steps never finished (retry / escalate these), and what remains
    incomplete = []
    for node in plan.graph.nodes:
        stt = status.get(node.id)
        if stt in (NodeState.DONE, NodeState.COMPENSATED):
            continue
        err = next((e.payload.get("error") or e.payload.get("reason") for e in reversed(events)
                    if e.type == "NodeFailed" and e.payload.get("node_id") == node.id), None)
        incomplete.append({"node_id": node.id, "capability": node.capability,
                           "status": getattr(stt, "value", None) or "not_run", **({"error": str(err)} if err else {})})
    if retained:
        out["retained_effects"] = retained
        # PARTIALLY_COMPLETED: some effects remain after a workflow that did not finish. Never "rolled back".
        out["partially_completed"] = bool(incomplete)
        if incomplete:
            out["incomplete_steps"] = incomplete
            out["completed_steps"] = [{"node_id": n.id, "capability": n.capability,
                                       "side_effecting": bool(n.side_effecting)}
                                      for n in plan.graph.nodes if status.get(n.id) == NodeState.DONE]
            out["recovery_actions"] = _recovery_actions(plan, incomplete, retained)
    costs = _retained_costs(rt, m, plan, retained, status)
    if costs:
        out["retained_costs"] = costs
    # `rolled_back` only when every executed consequential effect was VERIFIED undone by a real read-back and
    # nothing is left over (unverified, failed, acknowledged-as-remaining, irreversible, preserved or left).
    #  ... and every applied step is `compensated`, with no residual effect of any kind (declared, reported, unknown or unverified).
    steps, residuals = classify_steps(rt, m, plan, status, folded)
    out["step_classification"] = steps
    out["residual_effects"] = residuals
    out["rolled_back"] = bool(s["compensated"] and s["readback_only"] and steps and all(x["classification"] == COMPENSATED for x in steps)
                              and not residuals and not denied
                              and not (remaining or s["compensated_unverified"] or s["compensation_acknowledged"]
                                       or not_reversible or not_compensated or retained))
    return out


_ID_KEYS = ("cluster", "service", "target", "resource_id", "resource", "instance_id", "stack", "name", "endpoint")
_HOURLY_KEYS = ("hourly_usd", "estimated_hourly_usd")
_MONTHLY_KEYS = ("est_monthly_usd", "estimated_monthly_usd")


def _num(v) -> "float | None":
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def _cost_line(i: dict) -> str:
    who = ", ".join(f"{k}={v}" for k, v in (i.get("resource") or {}).items()) or "identifiers unknown"
    if i["cost_known"]:
        return (f"{i['capability']} [{who}]: still provisioned, ~${i['estimated_hourly_usd']}/h "
                f"(~${i['estimated_monthly_usd']}/month, {i['cost_source']}); stop with {i['action_to_stop_cost'] or 'a manual action'}")
    state = "POSSIBLY provisioned (the step failed)" if i.get("possibly_provisioned") else "still provisioned"
    return (f"{i['capability']} [{who}]: {state}, COST UNKNOWN ({i['cost_source']}); "
            f"check the provider and stop with {i['action_to_stop_cost'] or 'a manual action'}")


def _retained_costs(rt, m, plan, retained: list[dict], status: "dict | None" = None) -> dict:
    """Resources still provisioned (and costing money) after a failed mission: for retained effects, and for a FAILED
    step, whose capability declares ``compensation.incurs_ongoing_cost``. Cost comes ONLY from the forward result
    (``hourly_usd`` / ``est_monthly_usd``, the sky.optimize estimate of the approved placement); with none - or when the
    launch failed over to a different placement than the estimate describes - it is UNKNOWN (``null`` +
    ``cost_known: false``). A number is never invented. A FAILED step may have partly created resources: it is listed as
    ``possibly_provisioned`` with whatever identifiers its inputs carry."""
    status = status if status is not None else rt.repo.node_status(m.id)
    items: list[dict] = []
    cands = [(plan.graph.by_id(r["node_id"]), False) for r in retained]
    cands += [(n, True) for n in plan.graph.nodes if status.get(n.id) in (NodeState.FAILED, NodeState.RUNNING)]
    for node, failed in cands:
        spec = rt.registry.get(node.capability) if node is not None else None
        if spec is None or not C.incurs_ongoing_cost(spec):
            continue
        res: dict = {}
        if not failed:
            try:
                res = (rt._compensation_evidence(m.id, node.id) or {}).get("result")
            except Exception:  # noqa: BLE001
                res = None
        res = res if isinstance(res, dict) else {}
        src = dict(getattr(node, "inputs", None) or {})
        if isinstance(src.get("spec"), dict):
            src = {**src["spec"], **src}
        ids = {k: res[k] for k in _ID_KEYS if res.get(k) not in (None, "", [], {})}
        if failed:
            ids = {k: src[k] for k in _ID_KEYS if isinstance(src.get(k), (str, int)) and src.get(k) != ""}
        hourly = monthly = None
        why = "unknown"
        if failed:
            why = "unknown: the step failed, resources may exist"
        elif res.get("failed_over"):
            why = "unknown: launch failed over, the approved estimate describes another placement"
        else:
            hourly = next((v for v in (_num(res.get(k)) for k in _HOURLY_KEYS) if v is not None), None)
            monthly = next((v for v in (_num(res.get(k)) for k in _MONTHLY_KEYS) if v is not None), None)
            if hourly is None and monthly is not None:
                hourly = round(monthly / 730, 4)
            if monthly is None and hourly is not None:
                monthly = round(hourly * 730, 2)
            if hourly is not None:
                why = "forward result (approved estimate)"
        it = {"node_id": node.id, "capability": node.capability, "resource": ids,
              "estimated_hourly_usd": hourly, "estimated_monthly_usd": monthly,
              "cost_known": hourly is not None, "cost_source": why, "possibly_provisioned": failed,
              "action_to_stop_cost": node.undo or "",
              "note": "teardown is a separate, explicitly authorized action"}
        it["line"] = _cost_line(it)
        items.append(it)
    if not items:
        return {}
    known = [i["estimated_hourly_usd"] for i in items if i["cost_known"]]
    return {"resources": items,
            "estimated_hourly_usd": round(sum(known), 4) if known else None,
            "estimated_monthly_usd": round(sum(i["estimated_monthly_usd"] for i in items if i["cost_known"]), 2)
            if known else None,
            "unknown_cost_resources": [i["node_id"] for i in items if not i["cost_known"]],
            "complete": all(i["cost_known"] for i in items),
            "summary": "; ".join(i["line"] for i in items)}


def _recovery_actions(plan, incomplete: list[dict], retained: list[dict]) -> list[dict]:
    """What a human/operator must decide next. Never a rollback: reversing a preserved effect is a NEW decision."""
    acts = [{"action": "start_new_mission_for_remaining_steps", "steps": [i["node_id"] for i in incomplete],
             "capabilities": [i.get("capability") for i in incomplete],
             "detail": "a FAILED mission is terminal and cannot be resumed: start a NEW mission covering only these "
                       "remaining steps (the completed steps listed in completed_steps are already in place)"}]
    reversible = [r["node_id"] for r in retained if r.get("reason") == "left_by_policy"]
    if reversible:
        acts.append({"action": "decide_explicit_compensation", "steps": reversible,
                     "detail": "retained by policy; undoing them needs an explicit failure_policy opt-in "
                               "(or a separate forward action) plus its own authorization"})
    other = [r["node_id"] for r in retained if r.get("reason") in ("irreversible", "undeclared_reversibility",
                                                                  "preserved_by_declaration")]
    if other:
        acts.append({"action": "manual_remediation_if_unwanted", "steps": other,
                     "detail": "not reversible by the system, or declared PRESERVE"})
    return acts


def _record_retained(rt, m, outcome: dict) -> None:
    """Append the retained-effects record to the durable log (execution history) when it CHANGED, so the
    history names every effect a failed workflow left behind and why, once per distinct state."""
    retained = outcome.get("retained_effects") or []
    if not retained and not outcome.get("retained_costs"):
        return
    last = next((e.payload for e in reversed(rt.store.for_mission(m.id)) if e.type == C.EV_RETAINED), None)
    if last is not None and last.get("retained_effects") == retained and \
            last.get("incomplete_steps") == outcome.get("incomplete_steps") and \
            last.get("retained_costs") == (outcome.get("retained_costs") or {}):
        return
    rt.store.append(C.EV_RETAINED, m.id, {
        "partially_completed": bool(outcome.get("partially_completed")), "retained_effects": retained,
        "incomplete_steps": outcome.get("incomplete_steps") or [], "failure_policy": outcome.get("failure_policy"),
        "completed_steps": outcome.get("completed_steps") or [], "recovery_actions": outcome.get("recovery_actions") or [],
        "retained_costs": outcome.get("retained_costs") or {}})


def settle(rt, m, plan) -> None:
    """Recompute the compensation part of ``m.outcome`` from the log."""
    out = {k: v for k, v in (m.outcome or {}).items() if k not in OUTCOME_KEYS}
    out.update(compute_outcome(rt, m, plan))
    m.outcome = out
    _record_retained(rt, m, out)


def outcome_from_log(rt, mission_id: str) -> dict:
    """Compensation outcome fields rebuilt from the durable log (rehydrate / explain)."""
    m = rt._missions.get(mission_id)
    plan = rt._plans.get(mission_id)
    if m is None or plan is None:
        return {}
    return compute_outcome(rt, m, plan)


# ── operator interventions (reached only through the authenticated routes / guarded runtime method) ──────────
class InterventionError(ValueError):
    """Wrong state / unknown node / nothing to do. Routes map this to 409/404."""


_FINAL_RETRY = ("the compensation of {node} cannot be retried: its {what} was refused ({rule}) under the authority recorded "
                "with the step's dispatch, the recorded allowed_capabilities or the binding, or because the undo is not a "
                "registered capability, none of which a retry can change; acknowledge it instead")


def _final_retry(node: str, v: dict) -> str:
    return _FINAL_RETRY.format(node=node, rule=v["final"], what="undo" if v["status"] == "denied" else "read-back")


def intervene(rt, m, action: str, *, actor: str, reason: str = "", node_id: str | None = None, identity: "dict | None" = None,
              authorizer=None, may_refund: bool = False) -> None:
    who = {k: v for k, v in (identity or {}).items() if k != "approver"}      # principal record / authenticated flag of the operator
    folded = C.fold_compensation(rt.store.for_mission(m.id))
    plan = rt._plans[m.id]
    now = time.time()
    if action == "retry":
        final = {n: v for n, v in folded.items() if v["status"] in ("failed", "skipped", "denied") and v.get("final")
                 and (node_id is None or n == node_id)}
        if node_id is not None and node_id in final:
            raise InterventionError(_final_retry(node_id, final[node_id]))
        retryable = [n for n, v in folded.items() if v["status"] in ("failed", "skipped", "denied")
                     and v["attempts"] < C.max_attempts() and n not in final and (node_id is None or n == node_id)]
        if not retryable and final:
            raise InterventionError("; ".join(_final_retry(n, v) for n, v in sorted(final.items())))
        if not retryable:
            raise InterventionError("no failed compensation is retryable (none failed, or max attempts reached: "
                                    "acknowledge instead)")
        released = []
        for nid in retryable:
            # A person who retries an undo that failed without a clear answer (no record, or an error that does not say whether it took
            # effect) says it did not take effect: its reservation is returned so the retry fits the limit the owner sized. The earlier
            # attempt stays on the record: its failure, this list and an annotation on the reservation say what was released and by whom.
            # Only a person or an approver decides that (``may_refund``); a requester's retry returns nothing. The calls that may have taken
            # effect stay counted in ``g<i>:sends``, which a release never lowers, and that count is held to the owner's limit.
            v = folded[nid]
            lease_id = f"{m.id}:{nid}:undo:a{v['attempt']}"
            rec = rt.authority.lease(lease_id) if rt.authority is not None else None
            if may_refund and rec is not None and rec["state"] in ("dispatched", "unknown") and not sender_alive(rt, lease_id) \
                    and rt.authority.reconcile(lease_id, executed=False):
                rt.authority.annotate(lease_id, reconcile_status="released_by_person_retry", released_by=actor, released_reason=reason[:200])
                released.append(lease_id)
        rt.store.append("CompensationRetryRequested", m.id, {"actor": actor, "reason": reason, "node_ids": retryable,
                                                             "at": now, **({"released_reservations": released} if released else {}), **who})
        rt._run_compensation(m, plan, authorizer)
    elif action == "approve":
        v = folded.get(node_id or "")
        if not v or v["status"] != "approval_required":
            raise InterventionError("that node has no compensation awaiting approval")
        # separation of duty: with MORE THAN ONE approver credential configured, the identity that approved
        # the forward step may not also approve its compensation. Identity granularity is role:tenant (or
        # "admin"), so this bites only across distinct approver identities; admin is exempt (single operator).
        if actor != "admin" and len(approver_tokens()) > 1:
            fwd = next((e.payload.get("approver") for e in rt.store.for_mission(m.id)
                        if e.type == "ApprovalGranted" and e.payload.get("node_id") == node_id), None)
            if fwd and fwd == actor:
                raise InterventionError("the approver of the forward step may not approve its compensation "
                                        "(separation of duty); another approver identity must")
        node = plan.graph.by_id(node_id)
        ev = rt._compensation_evidence(m.id, node_id) or {}
        inputs = C.undo_inputs(node, m.id, ev.get("result"))
        digest = inputs_hash(inputs)
        if digest != v.get("inputs_sha256"):
            raise InterventionError("the compensation inputs changed since approval was requested")
        rt.store.append(C.EV_APPROVED, m.id, {
            "node_id": node_id, "mission_id": m.id, "undo": node.undo, "attempt": v["attempt"],
            "inputs_sha256": digest, "approver": actor, "reason": reason, "at": now, "exp": now + APPROVAL_TTL_S, **who})
        rt._run_compensation(m, plan, authorizer)
    elif action in ("acknowledge", "verify_manually"):
        want = ("failed", "approval_required", "executed_unverified", "skipped", "denied") if action == "acknowledge" \
            else ("executed_unverified",)
        targets = [n for n, v in folded.items() if v["status"] in want and (node_id is None or n == node_id)]
        if not targets:
            raise InterventionError(f"nothing to {action.replace('_', ' ')}")
        for nid in targets:
            if action == "acknowledge":
                rt.store.append(C.EV_ACKNOWLEDGED, m.id, {"node_id": nid, "actor": actor, "reason": reason,
                                                          "undo": folded[nid].get("undo"), "at": now, **who})
            else:
                rt.store.append(C.EV_VERIFIED, m.id, {"node_id": nid, "undo": folded[nid].get("undo"),
                                                      "method": "manual", "actor": actor, "reason": reason,
                                                      "at": now, **who})
        settle(rt, m, plan)
    else:
        raise InterventionError(f"unknown compensation action {action!r}")


def attention_items(rt, mission_id: str) -> list[dict]:
    """needs-you items for compensation that needs a human."""
    folded = C.fold_compensation(rt.store.for_mission(mission_id))
    goal = rt.repo.goal(mission_id)
    items: list[dict] = []
    for nid, v in sorted(folded.items()):
        base = {"mission_id": mission_id, "node_id": nid, "goal": goal}
        if v["status"] == "approval_required":
            req = next((e for e in reversed(rt.store.for_mission(mission_id))
                        if e.type == C.EV_APPROVAL_REQUIRED and e.payload.get("node_id") == nid), None)
            p = req.payload if req else {}
            cleanup = bool(p.get("cleanup"))
            items.append({**base, "kind": "compensation_approval",
                          "title": (f"Approve CLEANUP of temporary resource {nid}" if cleanup
                                    else f"Approve compensation of {nid}"),
                          "why": (f"CLEANUP of a temporary resource only (other effects are preserved): " if cleanup else "")
                                 + f"run '{v.get('undo')}' (attempt {v['attempt']}) with exactly these inputs",
                          "undo": v.get("undo"), "inputs": p.get("undo_inputs"),
                          "inputs_sha256": p.get("inputs_sha256"), "decisions": ["approve_compensation", "acknowledge"]})
        elif v["status"] in ("authorized", "requested"):
            items.append({**base, "kind": "compensation_interrupted", "title": f"Compensation was interrupted: {v.get('undo')}",
                          "why": "the process stopped around the undo; a retry or an acknowledge records what happened first",
                          "decisions": ["retry_compensation", "acknowledge"]})
        elif v["status"] == "failed":
            exhausted = v["attempts"] >= C.max_attempts() or bool(v.get("final"))      # final: a retry cannot cure it
            items.append({**base, "kind": "compensation_failed", "title": f"Compensation failed: {v.get('undo')}",
                          "why": v.get("reason", ""), "attempts": v["attempts"],
                          "decisions": ["acknowledge"] if exhausted else ["retry_compensation", "acknowledge"]})
        elif v["status"] == "denied":
            items.append({**base, "kind": "compensation_denied", "title": f"Compensation not authorized: {v.get('undo')}",
                          "why": v.get("reason", "") + " (the forward effect remains)",
                          "decisions": ["acknowledge"] if v.get("final") else ["retry_compensation", "acknowledge"]})
        elif v["status"] == "skipped":
            items.append({**base, "kind": "compensation_skipped", "title": f"Compensation not safe now: {v.get('undo')}",
                          "why": v.get("reason", ""),
                          "decisions": ["acknowledge"] if v.get("final") else ["retry_compensation", "acknowledge"]})
        elif v["status"] == "executed_unverified":
            items.append({**base, "kind": "compensation_unverified", "title": f"Verify compensation: {v.get('undo')}",
                          "why": "the compensating action ran but nothing proved the effect is gone",
                          "decisions": ["verify_manually", "acknowledge"]})
    # A FAILED mission that kept effects in place (policy left them, a declaration PRESERVEs them, a precondition
    # held them back): surface them with the steps that never finished, so a human retries or escalates.
    m = rt._missions.get(mission_id)
    out = (m.outcome or {}) if m is not None else {}
    left = list(out.get("not_compensated") or [])
    actionable = [r for r in (out.get("retained_effects") or [])
                  if r.get("reason") in ("preserved_by_declaration", "precondition_not_met", "left_by_policy")]
    costs = dict(out.get("retained_costs") or {})
    if m is not None and m.state.value == "failed" and (left or actionable or costs) and not out.get("compensation_acknowledged"):
        items.append({"mission_id": mission_id, "goal": goal, "kind": "effects_left_in_place",
                      "title": f"Mission partially completed; {len(left) or len(actionable) or len(costs.get('resources') or [])} effect(s) were left in place",
                      "why": f"failure policy {out.get('failure_policy')}: succeeded effects are kept, not reversed",
                      "not_compensated": left, "not_reversible": list(out.get("not_reversible") or []),
                      "retained_effects": list(out.get("retained_effects") or []),
                      "incomplete_steps": list(out.get("incomplete_steps") or []),
                      "completed_steps": list(out.get("completed_steps") or []),
                      "recovery_actions": list(out.get("recovery_actions") or []),
                      "retained_costs": costs,
                      "cost_summary": costs.get("summary") or "no cost-bearing resource among the retained effects",
                      **({"legacy_policy_notice": out["legacy_policy_notice"]} if out.get("legacy_policy_notice") else {}),
                      **({"default_policy_warning": out["default_policy_warning"]} if out.get("default_policy_warning") else {}),
                      "decisions": ["manual_remediation", "escalate"]})
    return items
