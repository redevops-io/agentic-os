"""Operator SDK — how an agentic app becomes a capability operator (a v5 "process").

An app declares its capabilities (syscalls) once and gets, for free:
  * `GET /capabilities`  — the manifest the Mission Planner discovers + reasons over;
  * `POST /invoke`       — run a named capability with server-side idempotency dedupe
                           (exactly-once for side effects, keyed on the Idempotency-Key);
  * a `LocalOperatorClient` so the control plane can drive co-located operators in-process
    (no HTTP hop) while remote apps are driven by `HTTPOperatorClient`.

This is the seam that turns `agents/<app>` (today: an AgentConsole) into a Mission Runtime
operator without changing how the app runs standalone.

`POST /invoke` is decided by `invoke_gate.py` in every execution profile: a side-effecting capability runs only for an authenticated identity with
current, scoped authority and the applicable approval; the only non-production stand-in is an explicit, named `AuthorityTestPolicy`
(`Operator(test_policy=...)`). Every decision is audited. `Operator.invoke()` (in-process, used by `LocalOperatorClient`) is the trusted path and is not gated.

Idempotency cache: per-process, bounded LRU (AGENTIC_OS_IDEMPOTENCY_MAX, default 10000). Only results that
are not failure-shaped (``mission.verify.result_failed``) are cached — a failed or raised call re-executes
on retry (a side-effect-free staged ``pending_approval`` result is cached; the approved retry has its own key). With multiple replicas the cache is not shared (see ``approval.SharedStore``).
"""

from contextvars import ContextVar
import hashlib
import logging
import os
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Callable

from .authority_policy import AuthorityTestPolicy
from .compensation import CompensationSpec, coerce as coerce_compensation
from .types import CapabilityManifest, CapabilitySpec, NodeCost, to_jsonable

# Readback provenance only. This context is never consulted to grant authority.
verified_invocation = ContextVar("verified_invocation", default=None)

Handler = Callable[[dict], dict]


_log = logging.getLogger("agentic_os.operator")


def idempotency_max() -> int:
    try:
        n = int(os.environ.get("AGENTIC_OS_IDEMPOTENCY_MAX", "10000"))
    except ValueError:
        return 10000
    return n if n > 0 else 10000


def _warn_if_no_approval_secret(operator: str) -> None:
    """One startup warning (router mount time) when approved actions cannot be verified."""
    try:
        from .approval import _secret_bytes  # noqa: PLC0415
        if _secret_bytes():
            return
    except Exception:  # noqa: BLE001
        return
    _log.warning(
        "operator %s: AGENTIC_OS_APPROVAL_SECRET is not set, so approval tokens cannot be verified and approved "
        "actions will stay staged (fail closed). Run `agentic-os secrets init` (see docs/SECRETS.md) and give "
        "the same value to the mission runtime and every HTTP operator.", operator)


@dataclass
class Capability:
    """A capability spec bound to its handler."""
    spec: CapabilitySpec
    handler: Handler


def capability(name: str, handler: Handler, *, provides: list[str] | None = None,
               operator: str = "", inputs: dict[str, str] | None = None,
               outputs: dict[str, str] | None = None, side_effecting: bool = False,
               approval_required: bool = False, undo: str | None = None,
               permissions: list[str] | None = None, deterministic: bool = True,
               estimated_value: str = "medium", usd: float = 0.0, latency_ms: int = 0,
               required_authority: list[str] | None = None, isolation_class: str = "",
               network: list[str] | None = None,
               data_classifications: list[str] | None = None,
               concurrency_mode: str = "", concurrency_key: str = "",
               resource_keys: list[str] | None = None,
               max_parallelism: int | None = None,
               compensation: "dict | CompensationSpec | None" = None,
               irreversible: "bool | str" = False,
               mission_owned_temporary: bool = False,
               idempotency: str = "") -> Capability:
    """Ergonomic builder for one capability + its handler.

    Compensation (docs/COMPENSATION.md, explicit-only): a consequential capability DECLARES either
    ``compensation={"supported": True, "capability": "<id>", "requires_approval": bool, "verify": "<id>",
    "reversibility": "REVERSIBLE_EXPLICIT", "notes": "..."}`` (``undo=`` is the legacy shorthand) or
    ``irreversible="<why it cannot be undone>"``. Nothing is assumed reversible; the conformance lint flags a side-effecting
    capability that declares neither.

    The security fields (v0.3.x, all optional) are the metadata the opt-in Executor security seams read:
    `required_authority` feeds the delegated-authority gate (`authority_for`), `isolation_class` the
    sandbox seam (`isolation_for`), and `network`/`data_classifications` the SecurityMonitor's
    boundary telemetry. Declaring nothing leaves the capability unchanged.

    ``idempotency`` declares what a repeated identical request does at the provider: ``"provider-enforced"`` (the provider rejects a second
    identical request), ``"marker-reconciled"`` (looked up by a marker; absence is only evidence) or ``"none"``/``""`` (unknown, the default).
    Only ``provider-enforced`` lets the runtime re-dispatch the step on its own after an unknown outcome; every other value needs an
    authenticated operator (see ``MissionRuntime.reconcile_node``)."""
    comp = coerce_compensation(compensation)
    irr_note = irreversible.strip() if isinstance(irreversible, str) else ""
    irreversible = bool(irreversible)       # `irreversible="why"` carries the mandatory note
    if comp is not None and comp.supported and not undo:
        undo = comp.capability        # one source of truth: the declared compensating capability
    spec = CapabilitySpec(
        name=name, operator=operator, provides=provides or [], inputs=inputs or {},
        outputs=outputs or {}, side_effecting=side_effecting, approval_required=approval_required,
        undo=undo, compensation=comp, irreversible=irreversible, irreversible_note=irr_note,
        mission_owned_temporary=bool(mission_owned_temporary),
        permissions=permissions or [], deterministic=deterministic,
        estimated_value=estimated_value, cost=NodeCost(usd=usd, latency_ms=latency_ms),
        required_authority=required_authority or [], isolation_class=isolation_class,
        network=network or [], data_classifications=data_classifications or [],
        concurrency_mode=concurrency_mode, concurrency_key=concurrency_key,
        resource_keys=resource_keys or [], max_parallelism=max_parallelism, idempotency=idempotency,
    )
    return Capability(spec=spec, handler=handler)


def pending_approval(action: str, **preview) -> dict:
    """The uniform 'staged, awaiting approval' result a side-effecting handler returns when it is invoked
    WITHOUT a runtime-delivered ``_approval``. A consequential capability must perform its real side effect
    ONLY after a genuine approval (the resumed Mission node carries ``_approval``; the open HTTP /invoke
    strips forged markers), so on the ungoverned path it stages this instead of acting. ``preview`` carries
    the declared-output marker set to a falsey value (so the N4 read-back still fails) plus any safe context."""
    return {"status": "pending_approval", "action": action, "executed": False, **preview}


def idempotency_wait_s() -> float:
    """How long a duplicate call waits for the in-flight one (``AGENTIC_OS_IDEMPOTENCY_WAIT_S``, default 300)."""
    try:
        return float(os.environ.get("AGENTIC_OS_IDEMPOTENCY_WAIT_S", "300"))
    except ValueError:
        return 300.0


# The idempotency key of the call being executed, readable by a handler that must forward it to a provider
# (a handler only receives ``inputs``; without this the provider-facing request carried an EMPTY key and the
# provider-side / TaskManager idempotent start was silently off).
import contextvars as _cv  # noqa: E402

CURRENT_IDEMPOTENCY_KEY: "_cv.ContextVar[str]" = _cv.ContextVar("operator_idempotency_key", default="")


class Operator:
    """One app's capability operator: manifest + handlers + idempotency dedupe.

    ``POST /invoke`` (``router()``) runs a side-effecting capability only for an authenticated identity with current, scoped authority and
    the applicable approval, in every execution profile (``invoke_gate``). ``test_policy`` is the one non-production way to run without
    an envelope or an approval: an explicit, named ``AuthorityTestPolicy`` (constructor argument, ``AGENTIC_OS_OPERATOR_TEST_POLICY`` file,
    or this class attribute set by a test suite). With none configured every side-effecting /invoke is refused. In production a policy
    given to the constructor or the environment raises ``ProfileError`` and the class attribute is ignored."""

    #: non-production only: the explicit, named stand-in for an owner's envelope / approval on /invoke (see authority_policy.py). None = none.
    test_policy: "AuthorityTestPolicy | None" = None

    def __init__(self, name: str, capabilities: list[Capability], *, test_policy: "AuthorityTestPolicy | None" = None,
                 audit_store=None, authority_keys=None, principal_verifier=None):
        self.name = name
        from .invoke_gate import ENV_REMOVED_FLAG, InvokeAudit, InvokeGate, test_policy_from_env  # noqa: PLC0415
        from .profile import ProfileError, is_production  # noqa: PLC0415
        configured = test_policy if test_policy is not None else test_policy_from_env()
        if configured is not None:
            if is_production():
                raise ProfileError("an AuthorityTestPolicy is never honoured in the production profile: the owner's envelope and a human "
                                   "approval are the only authority there")
            self.test_policy = configured
        if os.environ.get(ENV_REMOVED_FLAG, "").strip() == "1":
            _log.warning("%s is no longer honoured: a mandatory approval is waived only by an explicit AuthorityTestPolicy that lists the "
                         "capability under 'unapproved' (non-production only)", ENV_REMOVED_FLAG)
        for c in capabilities:
            c.spec.operator = c.spec.operator or name
        self.manifest = CapabilityManifest(operator=name, capabilities=[c.spec for c in capabilities])
        self._handlers: dict[str, Handler] = {c.spec.name: c.handler for c in capabilities}
        self._specs: dict[str, CapabilitySpec] = {c.spec.name: c.spec for c in capabilities}
        # (capability, inputs-hash, idem key) -> first SUCCESSFUL result (exactly-once). PER-PROCESS, bounded LRU.
        self._seen: "OrderedDict[tuple, dict]" = OrderedDict()
        self._seen_scope: dict = {}                    # dedupe key -> the authorisation scope digest the cached result was produced under
        self._seen_lock = threading.Lock()
        from .approval import default_replay_guard  # noqa: PLC0415
        # per-process by default; AGENTIC_OS_REPLAY_DB makes approval nonces durable across restarts/workers.
        # In the production profile a durable, shared store is REQUIRED (default_replay_guard refuses to start without).
        self.replay_guard = default_replay_guard()
        # Optional: the same durable authority ledger the runtime uses, so the operator can settle (or mark UNKNOWN) the
        # reservation behind an authorization it consumed. Needed for direct-action authorizations (no runtime to settle).
        self.authority = _operator_authority()
        self.calls: "deque[tuple[str, str]]" = deque(maxlen=10_000)  # (capability, idempotency_key) — recent, for assertions
        self._inflight: dict[tuple, dict] = {}   # dedupe key -> {"done": Event, "result": ..., "ok": bool}
        # the /invoke decision (identity, authority, approval) and its audit trail
        self.gate = InvokeGate(self, audit=InvokeAudit(name, audit_store) if audit_store is not None else None,
                               authority_keys=authority_keys, principal_verifier=principal_verifier)

    def invoke(self, capability: str, inputs: dict, idempotency_key: str = "",
               *, secrets: "dict | None" = None) -> dict:
        from .approval import canonical  # noqa: PLC0415
        # AUTHORISE FIRST (FR-05): before the idempotency cache, the in-flight claim or anything else. A revoked grant must not be answered from a cached result,
        # and a denial is never cached (a later grant works with the same key).
        from ..app_gate import operator_denial, operator_scope, principal_key  # noqa: PLC0415
        _deny = operator_denial(self.name, capability, self)
        if _deny:
            return {"status": "denied", "executed": False, "error": f"[blocked] {capability}: {_deny}"}
        # Dedupe on (capability, canonical inputs, key): the same key with different capability/inputs is a
        # different call. `_approval` stays IN the hash so an approved retry is never served the staged result.
        try:
            # the caller's ephemeral credential material scopes the key: two tenants never share a result
            _ctx = hashlib.sha256(canonical(secrets or {})).hexdigest() if secrets else ""
            _dk = (capability, canonical({k: v for k, v in (inputs or {}).items()
                                          if k not in {"_mission", "_goal", "_node"}}), idempotency_key, _ctx, principal_key(self.name))
        except Exception:  # noqa: BLE001
            _dk = None
        if not (idempotency_key and _dk is not None):
            return self._execute(capability, inputs, idempotency_key, _dk, secrets)
        # Per-key in-flight claim: concurrent identical calls wait for the first and share its outcome, so the
        # handler runs once. If the first call raised, waiters retry (a failure is never cached).
        while True:
            with self._seen_lock:
                if _dk in self._seen:
                    # the cache sits INSIDE the authorised scope: a hit counts only when the CURRENT effective scope equals the one the entry was produced under
                    _now, _was = operator_scope(self.name, capability), self._seen_scope.get(_dk, "")
                    if _now == _was:
                        self._seen.move_to_end(_dk)
                        return self._seen[_dk]
                    spec = self._specs.get(capability)
                    if spec is not None and getattr(spec, "side_effecting", False):
                        # re-running would repeat the side effect, returning the old body would hand out what the old scope produced: refuse, use a new key
                        return {"status": "denied", "executed": False, "error": f"[blocked] {capability}: the authorised scope of this idempotency key changed since "
                                                                               "it was used; retry with a new idempotency key"}
                    self._seen.pop(_dk, None)
                    self._seen_scope.pop(_dk, None)                                              # a read: executed again inside the current scope
                slot = self._inflight.get(_dk)
                leader = slot is None
                if leader:
                    slot = self._inflight[_dk] = {"done": threading.Event(), "ok": False, "result": None}
            if leader:
                break
            if not slot["done"].wait(idempotency_wait_s()):
                raise TimeoutError(f"{capability}: an identical call is still in flight")
            if slot["ok"]:
                return slot["result"]
        try:
            result = self._execute(capability, inputs, idempotency_key, _dk, secrets)
            slot["result"], slot["ok"] = result, True
            return result
        finally:
            with self._seen_lock:
                self._inflight.pop(_dk, None)
            slot["done"].set()

    def _lease_outcome(self, claims, spec, *, executed) -> None:
        """Settle or mark UNKNOWN the reservation behind a consumed authorization (idempotent with the runtime's own
        bookkeeping). `executed` True: settle. False (a staged preview): the effect did not happen. None: it may have."""
        if not claims or self.authority is None:
            return
        lease = claims.get("lease_id", "")
        try:
            if executed is True:
                self.authority.settle(lease)
            elif executed is False or spec is None or not spec.side_effecting:
                self.authority.reconcile(lease, executed=False)
            else:
                self.authority.unknown(lease)
        except Exception:  # noqa: BLE001 - bookkeeping must never turn a result into a failure
            pass

    def _execute(self, capability: str, inputs: dict, idempotency_key: str, _dk, secrets: "dict | None") -> dict:
        fn = self._handlers.get(capability)
        if fn is None:
            raise KeyError(f"operator '{self.name}' has no capability '{capability}'")
        # Authorisation WHERE EXECUTION HAPPENS (basic permissions, AGPL): the grant for this capability is checked before the handler runs.
        # Separate from approval (the route / runtime checks that before this point). A no-op unless AGENTIC_OS_PERMISSIONS is on for this app.
        from ..app_gate import operator_denial  # noqa: PLC0415
        _deny = operator_denial(self.name, capability, self)
        if _deny:
            return {"status": "denied", "executed": False, "error": f"[blocked] {capability}: {_deny}"}
        self.calls.append((capability, idempotency_key))
        # A handler that declares a second parameter receives the ephemeral redeemed credential material
        # (mirrors InMemoryOperatorClient). `secrets` is never persisted — the dedupe cache holds the
        # result only — so a capability can use a broker-issued credential without it entering any log.
        import inspect  # noqa: PLC0415
        try:
            arity = len(inspect.signature(fn).parameters)
        except (TypeError, ValueError):
            arity = 1
        _tok = CURRENT_IDEMPOTENCY_KEY.set(idempotency_key or "")
        try:
            result = (fn(inputs, secrets or {}) if arity >= 2 else fn(inputs)) or {}
        finally:
            CURRENT_IDEMPOTENCY_KEY.reset(_tok)
        # Read-back contract (N4) — see below.
        spec = self._specs.get(capability)
        outs = list((getattr(spec, "outputs", None) or {}).keys()) if spec else []
        # Compatibility markers are synthesised ONLY for successful NON-side-effecting reads. A side-effecting
        # capability never receives a synthesised output key: it must return its own proof of the write (a real
        # read-back), otherwise the Mission verifier reads the declared key back as ABSENT and REJECTS. A result
        # that signals failure / denial / pending is likewise left as-is, so a LAPI 403 or a failed write can
        # never be minted into `{key: True}` and read back as success.
        # The failure classifier is shared with the Mission verifier (mission.verify.result_failed) so the two
        # can never disagree about what a failure looks like.
        from .verify import result_failed  # noqa: PLC0415
        _failed = result_failed(result, side_effecting=bool(getattr(spec, "side_effecting", False)),
                                declares_outputs=bool(outs))[0]
        can_synthesize_marker = bool(spec and not getattr(spec, "side_effecting", False))
        if (can_synthesize_marker and isinstance(result, dict) and result and outs
                and not _failed and not any(k in result for k in outs)):
            result = {**result, **{k: True for k in outs}}
        # Cache ONLY successes: a failed / staged (pending_approval) / empty-write result must not pin the key,
        # so a retry after the backend recovers (or after approval) re-executes.
        # A staged ("pending_approval") result is side-effect-free and keyed WITHOUT `_approval`, so caching it
        # cannot block the approved retry (which carries `_approval`, hence a different key) and keeps staging
        # idempotent. Every other failure-shaped result is left uncached.
        from .verify import is_staged  # noqa: PLC0415
        from ..app_gate import operator_scope  # noqa: PLC0415
        if idempotency_key and _dk is not None and (not _failed or is_staged(result)):
            cap = idempotency_max()
            with self._seen_lock:
                self._seen[_dk] = result
                self._seen_scope[_dk] = operator_scope(self.name, capability)
                self._seen.move_to_end(_dk)
                while len(self._seen) > cap:
                    old, _ = self._seen.popitem(last=False)
                    self._seen_scope.pop(old, None)
        return result

    # ── HTTP surface (mount into the app's FastAPI) ──────────────────────────
    def router(self):
        from fastapi import APIRouter, Header, HTTPException, Request, Response
        from pydantic import BaseModel

        _warn_if_no_approval_secret(self.name)
        router = APIRouter(tags=[f"operator:{self.name}"])

        class InvokeBody(BaseModel):
            capability: str
            inputs: dict = {}
            idempotency_key: str = ""
            mission_id: str | None = None
            node_id: str | None = None
            approval_token: str | None = None
            authorization: str | None = None      # execution authorization (execution_auth.py), issued by a trusted control point

        @router.get("/_security")
        def security():
            """Effective security posture of THIS operator, for readiness checks and Edge Sentinel."""
            from .profile import status  # noqa: PLC0415
            from ..app_gate import authorization_fields  # noqa: PLC0415
            posture = status(self.authority, replay_durable=bool(getattr(self.replay_guard, "durable", None)
                                                                 or type(self.replay_guard).__name__ == "SqliteReplayGuard"))
            tp = self.gate.policy()
            if tp is not None:
                posture["warnings"] = [*posture["warnings"], f"/invoke runs under the explicit test policy {tp.name!r} (non-production only)"]
                posture["ok"] = False
            # what a side-effecting /invoke needs, in every profile; the test policy in force (if any) is named here
            invoke = {"identity_required": True, "authority_checked_at_call_time": True, "approval_enforced": True,
                      "test_policy": ({**tp.to_record(), "digest": tp.digest()} if tp is not None else None)}
            return {**posture, **authorization_fields(self.name), "invoke": invoke}

        @router.get("/capabilities")
        def capabilities():
            return to_jsonable(self.manifest)

        @router.post("/invoke")
        def invoke(request: Request, response: Response, body: InvokeBody, idempotency_key: str | None = Header(default=None),
                   authorization: str | None = Header(default=None),
                   x_control_token: str | None = Header(default=None, alias="X-Control-Token")):
            from .control_auth import authorize_operator_invoke  # noqa: PLC0415
            from .invoke_gate import InvokeRefused  # noqa: PLC0415
            # KD-4: the CALLER credential is X-Control-Token (or, for existing callers, Authorization: Bearer); with the header present Authorization belongs to the END USER's identity
            hdr = request.headers
            duplicated = len(hdr.getlist("x-control-token")) > 1 or len(hdr.getlist("authorization")) > 1          # BB-02
            caller = authorize_operator_invoke(authorization, x_control_token, duplicated=duplicated)
            # A tenant-token caller IS that tenant: a body `_tenant` naming another tenant is refused, and the
            # authenticated tenant is what the handler sees. Admin / anonymous-dev callers keep the body value.
            if caller.tenant is not None:
                claimed = (body.inputs or {}).get("_tenant")
                if claimed not in (None, "") and str(claimed) != caller.tenant:
                    raise HTTPException(403, "tenant does not match the authenticated credential")
            key = body.idempotency_key or idempotency_key or ""
            gate = self.gate
            # 1. IDENTITY (all profiles): a side-effecting call needs an authenticated principal (or the named test identity of an explicit test policy).
            #    Decided before anything single-use is consumed. The credential-less development caller is not an identity.
            try:
                who = gate.identify(caller, body.capability, key)
            except InvokeRefused as e:
                raise HTTPException(e.status, e.message, headers=e.headers or None)
            # AUTHORISE, THEN APPROVE, THEN EXECUTE: the grant is asked BEFORE anything about approval. A caller who may not run the capability gets the denial, never an approval prompt, a 403 about
            # execution authorization or a 404 (those would reveal that the capability exists and has side effects, and let the caller queue requests for the approvers), and a denied call consumes
            # nothing single-use (an approval token or an execution-authorization nonce is verified only below). A no-op when permissions are not requested.
            from ..app_gate import operator_denial  # noqa: PLC0415
            _deny = operator_denial(self.name, body.capability, self)
            if _deny:
                return {"result": {"status": "denied", "executed": False, "error": f"[blocked] {body.capability}: {_deny}"}}
            # The HTTP /invoke is the UNTRUSTED "try" surface, so strip runtime-only approval markers a caller
            # could forge to bypass a gate: a direct POST of `{"_approval": true}` must NOT make a consequential
            # handler execute (it stages / stays pending instead). The runtime delivers a real approval through
            # the trusted in-process invoke (co-located) or an authenticated internal channel — never this open
            # endpoint — so legitimate approval flows are unaffected.
            from .approval import approval_token_binding, strip_approval_keys, verify_approval_token  # noqa: PLC0415
            from .execution_auth import strip_exec_auth_keys, verify_execution_authorization  # noqa: PLC0415
            inputs = strip_exec_auth_keys(strip_approval_keys(body.inputs or {}))
            # An execution authorization is the proof a trusted control point decided THIS call. It is verified before
            # anything else and the mission identity is taken from its signed claims, never from the request body.
            claims = None
            if body.authorization:
                claims = verify_execution_authorization(
                    None, body.authorization, operator=self.name, capability=body.capability, inputs=inputs,
                    tenant=caller.tenant, idempotency_key=key, replay_guard=self.replay_guard)
                if claims is None:
                    _warn_unverified_authorization()
                else:
                    inputs["_mission"] = claims["mission_id"]       # a forged body mission_id changes nothing
            # A runtime-delivered approval arrives ONLY as a signed, operator/capability/inputs-bound,
            # single-use token. Verified => inject the marker AFTER the strip. Anything else => ignored (stages).
            marker, approval_mission = None, ""
            if body.approval_token:
                approved_for: dict = {}
                marker = verify_approval_token(None, body.approval_token, operator=self.name,
                                               capability=body.capability, inputs=inputs,
                                               mission_id=body.mission_id, node_id=body.node_id,
                                               caller_tenant=caller.tenant, binding=approved_for,
                                               replay_guard=self.replay_guard)
                if marker is not None:
                    inputs["_approval"] = marker
                    if approved_for.get("tenant"):
                        inputs["_tenant"] = approved_for["tenant"]      # the tenant whose work was approved, not a body claim
                    approval_mission = approval_token_binding(body.approval_token).get("mission_id") or ""
                else:
                    _warn_unverified_approval()
            spec = self._specs.get(body.capability)
            # 2 + 3. CURRENT SCOPED AUTHORITY and the APPLICABLE APPROVAL (all profiles, see invoke_gate.py). Refused here, the handler neither runs nor stages.
            try:
                decision = gate.authorize(who, body.capability, inputs, claims=claims, approval=marker,
                                          approval_mission=approval_mission, key=key)
            except InvokeRefused as e:
                raise HTTPException(e.status, e.message, headers=e.headers or None)
            if decision.stage:
                # F21: `approval_required` is the capability's own statement that a human decides, in EVERY profile: without a verified
                # human approval the handler does not run, it stages (the same preview the mission runtime treats as "not executed").
                return {"result": pending_approval(body.capability, reason="approval_required",
                                                   message="this capability needs a human approval; nothing was done")}
            if decision.basis.startswith("test_policy:") or who.test_identity:
                response.headers["X-Authority-Basis"] = decision.basis or f"test_policy:{who.test_identity}"
            if decision.approval.startswith("waived:"):
                response.headers["X-Authority-Approval"] = decision.approval        # a mandatory approval was waived by the named test policy
            if claims is not None and claims.get("dispatch_by") == "operator":
                # A direct-action authorization: the reservation is still RESERVED and THIS is the dispatch. Only one
                # caller on one replica can win it, and a swept/expired/released reservation can never be dispatched.
                if self.authority is None or not self.authority.dispatch_once(claims["lease_id"]):
                    raise HTTPException(403, "this authorization can no longer be dispatched (already used, released "
                                             "or the operator has no authority ledger)")
            if caller.tenant is not None:
                inputs["_tenant"] = caller.tenant
            binding = None
            if marker is not None and approved_for.get("tenant") and approval_mission:
                node = approval_token_binding(body.approval_token).get("node_id")
                if node:
                    binding = (approved_for["tenant"], approval_mission, node, body.capability)
            context = verified_invocation.set(binding)
            try:
                result = self.invoke(body.capability, inputs, key)
            except KeyError as e:
                raise HTTPException(404, str(e))
            except BaseException:
                self._lease_outcome(claims, spec, executed=None)      # may have executed: UNKNOWN, never retried by token
                raise
            finally:
                verified_invocation.reset(context)
            from .verify import is_staged  # noqa: PLC0415
            self._lease_outcome(claims, spec, executed=not is_staged(result))
            return {"result": result}

        return router


_WARN_AT: dict = {}


def _operator_authority():
    """The authority guard from AGENTIC_OS_AUTHORITY_DB when configured, else None (the operator then does not settle)."""
    import os  # noqa: PLC0415
    from .authority import ENV_DB, authority_from_env  # noqa: PLC0415
    return authority_from_env() if os.environ.get(ENV_DB, "").strip() else None


def _warn_unverified_authorization() -> None:
    """Rate-limited WARNING: an execution authorization did not verify (wrong operator/capability/inputs/tenant,
    expired, forged, or replayed). Never logs the token."""
    import logging  # noqa: PLC0415
    import time as _t  # noqa: PLC0415
    now = _t.time()
    if now - _WARN_AT.get("authz", 0.0) >= 60:
        _WARN_AT["authz"] = now
        logging.getLogger("agentic_os.operator").warning("an execution authorization did not verify: the call is "
                                                         "treated as unauthorised (refused in production)")


def _warn_unverified_approval() -> None:
    """Rate-limited (1/min per reason) WARNING: an approval_token did not verify, so approved actions stay
    staged. Never logs the token or the secret."""
    import logging, time  # noqa: PLC0415
    from .approval import ENV_SECRET, _secret_bytes  # noqa: PLC0415
    reason = "mismatch" if _secret_bytes() else "no-secret"
    now = time.monotonic()
    if now - _WARN_AT.get(reason, -1e9) < 60:
        return
    _WARN_AT[reason] = now
    why = ("approval token failed verification (secret mismatch, expired, replayed or tampered)"
           if reason == "mismatch" else f"{ENV_SECRET} is not configured on this operator")
    logging.getLogger("agentic_os.operator").warning(
        "%s; approved actions will stay staged. Run `agentic-os secrets init` and use the SAME "
        "%s on the runtime and every operator (docs/SECRETS.md).", why, ENV_SECRET)


class LocalOperatorClient:
    """An `OperatorClient` over in-process Operator objects — the control plane driving
    co-located operators without an HTTP hop. Remote apps use HTTPOperatorClient instead."""

    def __init__(self, operators: dict[str, Operator]):
        self._ops = operators

    def invoke(self, operator: str, capability: str, inputs: dict, idempotency_key: str,
               *, secrets: "dict | None" = None) -> dict:
        op = self._ops.get(operator)
        if op is None:
            raise KeyError(f"no operator '{operator}' registered")
        return op.invoke(capability, inputs, idempotency_key, secrets=secrets)
