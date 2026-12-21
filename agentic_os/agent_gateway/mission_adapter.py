"""Phase 2 — bind the gateway's Mission seams to the live Mission Runtime (plan §4).

``missions.delegate_goal`` is the flagship: an external agent hands a *goal*, and ReDevOps retains
control of execution — the Mission Runtime plans it, gates side effects on human approval, verifies,
and can pause/resume. The gateway does not re-implement any of that; this adapter is a thin, pure
mapping onto the runtime's public methods, so "policy cannot be bypassed" is a property of routing
through the runtime, not of gateway logic.

Duck-typed on purpose: it accepts any object exposing ``create_mission`` / ``run`` / ``missions`` /
``inbox`` / ``explain`` / ``suspend`` / ``resume`` (the real :class:`MissionRuntime`, or a test
double), so this module needs no import of the runtime and its heavy dependencies.

``create_mission`` must accept ``constraints``, ``policy_refs``, ``allowed_capabilities``, ``principal`` and the gateway origin, tenant and
``inputs`` as keyword arguments, as :class:`MissionRuntime` does. There is no fallback for a runtime that does not:
retrying without ``principal`` and the grants would create a mission that records no requester and runs under no
authority, so the ``TypeError`` reaches the caller and nothing is created.
"""
from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any, List

from .gateway import MissionDelegation
from .contracts import GatewayPrincipal


def _state_name(mission: Any) -> str:
    st = getattr(mission, "state", "")
    return getattr(st, "name", None) or str(st)


class MissionRuntimeAdapter:
    """Implements the gateway's ``MissionPort`` (delegate) and ``MissionReadPort`` (list/get/
    explain/pending_approvals) plus pause/resume control, over a Mission Runtime."""

    def __init__(self, runtime: Any, *, auto_run: bool = True) -> None:
        self.rt = runtime
        self.auto_run = auto_run          # start execution on delegate; the mission still gates itself

    # ── MissionPort ────────────────────────────────────────────────────────────
    def delegation_scope(self, *, principal: GatewayPrincipal, arguments: dict, request_id: str,
                         authorize, authority, envelope) -> tuple[list[str], list[str], dict]:
        """Intersect deployment grants, authenticated scopes and current permissions before creation."""
        from agentic_os.mission.grants import permits, required_permissions
        from agentic_os.mission.path_grants import grants_for
        from .principals import is_customer_agent

        grants, allowed = grants_for("gateway", getattr(self.rt, "registry", None))
        if set(arguments) - {"goal", "constraints", "idempotency_key"}:
            raise ValueError("unexpected delegated mission inputs")
        if not all(isinstance(x, str) and x.strip() and "*" not in x
                   for x in (principal.tenant, principal.subject, request_id)):
            raise ValueError("delegation needs a tenant, subject and request id")
        if is_customer_agent(principal) or not authorize or not authorize(principal.principal, "missions.delegate"):
            raise PermissionError("mission delegation is not authorized")
        if (authority is None) != (envelope is None) or getattr(self.rt, "authority", None) is not authority:
            raise PermissionError("missing delegation authority")
        if envelope is not None:
            # Only the default key is reconstructed identically on restart. Use the same guard for live
            # resource, budget, revocation and tier checks.
            if (callable(getattr(self.rt, "authority_key", None))
                    or envelope.tenant != principal.tenant or envelope.principal != principal.subject
                    or envelope.mission_id != f"{principal.tenant}:{principal.subject}"):
                raise PermissionError("mission cannot retain the delegating authority")

        if (not isinstance(principal.scopes, (tuple, list)) or "*" in principal.scopes
                or "missions.delegate" not in principal.scopes):
            raise PermissionError("delegation requires explicit scopes")
        grants = [g for g in grants if g in principal.scopes and authorize(principal.principal, g) is True]
        caps = [c for c in self.rt.registry.all() if permits(c, grants) and (allowed is None or c.name in allowed)]
        if envelope is not None:
            caps = [c for c in caps if any(fnmatchcase(c.name, g.capability) for g in envelope.grants)
                    and not any(fnmatchcase(c.name, pat) for pat in envelope.forbidden)]
        if not caps:
            raise PermissionError("no delegated mission capability is authorized")
        needed = {p for c in caps for p in required_permissions(c)}
        origin = {"request_id": request_id, "client_id": principal.client_id, "workspace": principal.effective_workspace,
                  "subject": principal.subject, "actor_kind": principal.actor_kind or principal.principal.kind,
                  "tenant": principal.tenant}
        if envelope is not None:
            # Quota reservation is not a grant. Revocation and expiry can change without
            # changing the envelope digest. Recheck the live chain without charging twice.
            from agentic_os.mission.authority import Action, Verdict
            from .capabilities import MISSIONS_DELEGATE_GOAL
            manifest = MISSIONS_DELEGATE_GOAL
            live = authority.check(envelope.mission_id, principal.tenant, Action(
                capability=manifest.name, arguments=dict(arguments), risk_tier=int(manifest.risk_tier),
                side_effecting=manifest.side_effecting))
            if not envelope.may_delegate or live.verdict is not Verdict.ALLOW or live.envelope_digest != envelope.digest():
                raise PermissionError("delegation authority changed")
            origin.update(authority_key=envelope.mission_id, authority_digest=envelope.digest(),
                          parent_digest=envelope.parent_digest)
        return [g for g in grants if g in needed], sorted(c.name for c in caps), origin

    def delegate(self, goal: str, *, constraints, principal: GatewayPrincipal,
                 arguments: dict, request_id="", authorize=None, authority=None, envelope=None,
                 expected_scope=None, scope_refused=None) -> MissionDelegation:
        try:
            scope = self.delegation_scope(principal=principal, arguments=arguments, request_id=request_id,
                                          authorize=authorize, authority=authority, envelope=envelope)
            if expected_scope is not None and scope != expected_scope:
                raise PermissionError("delegation scope changed before creation")
        except Exception:
            if scope_refused is not None:
                scope_refused()
            raise
        grants, allowed, origin = scope
        mission = self.rt.create_mission(goal, constraints=list(constraints or ()),
                                         policy_refs=grants, allowed_capabilities=allowed,
                                         principal=principal.subject, tenant=principal.tenant, gateway_origin=origin,
                                         inputs={"goal": goal, "constraints": list(constraints or ())})
        state = _state_name(mission)
        if self.auto_run and state != "FAILED":
            # run() drives the governed graph and RETURNS parked at a human gate (WAITING_HUMAN),
            # succeeded, or blocked (FAILED) — it does not push past an approval on its own.
            mission = self.rt.run(mission.id)
            state = _state_name(mission)
        return MissionDelegation(mission_id=mission.id, state=state,
                                 needs_approval=(state == "WAITING_HUMAN"))

    # ── MissionReadPort ────────────────────────────────────────────────────────
    def list(self) -> List[dict]:
        return list(self.rt.missions())

    def get(self, mission_id: str) -> dict:
        for m in self.rt.missions():
            if m.get("id") == mission_id:
                return m
        return {"id": mission_id, "state": "unknown"}

    def explain(self, mission_id: str) -> dict:
        return self.rt.explain(mission_id)

    def pending_approvals(self) -> List[dict]:
        return list(self.rt.inbox())

    # ── control (bounded writes) ─────────────────────────────────────────────────
    def pause(self, mission_id: str, *, actor: str,
              reason: str = "paused via agent gateway") -> dict:
        m = self.rt.suspend(mission_id, actor=actor, reason=reason)
        return {"id": mission_id, "state": _state_name(m)}

    def resume(self, mission_id: str, *, actor: str) -> dict:
        m = self.rt.resume(mission_id, actor=actor)
        return {"id": mission_id, "state": _state_name(m)}
