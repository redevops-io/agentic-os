"""The governed MCP bridge: discovery -> typed contract -> pin -> policy -> permission -> approval -> execution -> receipt -> read-back -> state.

The bridge adds no execution framework. It makes MCP tools capabilities of the existing ones:

* the Agent Gateway carries identity, permission, risk tier, approval (exact-action, below), idempotency, the authority ledger
  (a side-effecting call that errors leaves an UNKNOWN reservation, so it is not sent again), egress and the hash-chained audit;
* the Mission runtime reaches the same tools through ``operator.build_operator`` and its own approval, reconciliation and compensation;
* the Integration Plane's Obligation engine classifies the read-back; its reconciliation probes and evidence rules resolve unknown outcomes.

What is new is only what an MCP tool needs that those do not have: the pin on the tool's description and schema, the provider data-use
policy check, the sandbox for the server's text and results, and the journal that makes "sent, outcome unknown" survive a crash.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple

from agentic_os.agent_gateway.approvals import InboxApprovalStore
from agentic_os.agent_gateway.contracts import (
    CapabilityKind, CapabilityManifest, DataClass, GatewayRequest)
from agentic_os.agent_gateway.idempotency import IdempotencyError, canonical_arguments
from agentic_os.agent_gateway.registry import CapabilityRegistry, HandlerResult

from . import journal as J
from . import readback as RB
from . import schemas
from .config import McpConfig, ToolDeclaration
from .pins import PinStore, schema_hash
from .policy import (
    DEFAULT_USES, GATEWAY_RETURN_USES, DataUse, PolicyResolver, ProviderPolicy, Provenance, decide)
from .registry_policy import RegistryPolicyResolver
from .sanitize import bound_result, clean_text
from .transport import McpCallError, McpTransport

_log = logging.getLogger(__name__)

READY, UNPINNED, CHANGED, MISSING, QUARANTINED = "ready", "unpinned", "changed", "missing", "quarantined"
_PROTOCOL_REJECT_NOTE = "the server rejected the request"


# ── value objects ──────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class CallContext:
    """Who is calling and for what. ``uses`` is stated by the deployment, never taken from the agent's arguments."""
    tenant: str = ""
    subject: str = ""
    workspace: str = ""
    request_id: str = ""
    idempotency_key: str = ""
    approval_ref: str = ""
    uses: Optional[FrozenSet[DataUse]] = None
    agent: str = ""                        # the agent acting for ``subject`` (the gateway principal's client id); recorded, never a credential


@dataclass(frozen=True)
class McpReceipt:
    """Proof of what happened to one call, written to the journal for EVERY call (refused, failed, uncertain or done).
    ``status`` is the vocabulary of the platform's ActionReceipt (SUCCEEDED, FAILED, HELD) plus UNKNOWN for an outcome that is not known."""
    receipt_id: str
    call_id: str
    capability: str
    server: str
    tool: str
    status: str
    verification: str                  # verified | refuted | unverified | unknown | not_configured | not_applicable
    reason: str
    schema_hash: str
    args_sha256: str
    result_sha256: str = ""
    flags: Tuple[str, ...] = ()
    independence: str = ""
    request_id: str = ""
    subject: str = ""
    tenant: str = ""
    approval_ref: str = ""
    policy: Mapping[str, Any] = field(default_factory=dict)
    provenance: Mapping[str, Any] = field(default_factory=dict)
    integration_receipt: str = ""
    recovered: bool = False
    at: float = 0.0
    agent: str = ""                    # the agent that acted for ``subject`` (the effective principal is the pair); "" when none was stated

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["flags"] = list(self.flags)
        d["policy"], d["provenance"] = dict(self.policy), dict(self.provenance)
        return d

    def as_action_receipt(self):
        """The same fact as the projects plane's ``ActionReceipt`` (imported lazily: that package is heavy)."""
        from agentic_os.projects.contracts import ActionReceipt  # noqa: PLC0415
        return ActionReceipt(artifact_id=self.call_id, capability=self.capability, provider=f"mcp:{self.server}",
                             status="HELD" if self.status == "UNKNOWN" else self.status, external_id=self.result_sha256, error=self.reason,
                             decision_id=self.approval_ref, receipt_id=self.receipt_id)


@dataclass
class ExecutionResult:
    status: str                         # ok | failed | refused | uncertain | held
    call_id: str
    receipt: McpReceipt
    output: Optional[dict] = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def as_handler_result(self, decl: "ToolDeclaration") -> HandlerResult:
        """What the gateway expects. A failure carries a fixed code (and the call id, so the outcome can be looked up), never server text."""
        refs = (self.receipt.receipt_id, self.call_id)
        if self.ok:
            out = dict(self.output or {})
            out["receipt"] = self.receipt.to_dict() if decl.side_effecting else {"receipt_id": self.receipt.receipt_id, "call_id": self.call_id}
            return HandlerResult(ok=True, output=out, data_classes=decl.data_classes or (DataClass.INTERNAL,), evidence_refs=refs)
        return HandlerResult(ok=False, error=self.error, evidence_refs=refs)


@dataclass
class RecoveryResult:
    call_id: str
    outcome: str                        # confirmed_executed | confirmed_not_executed | unknown | already_settled | not_sent
    state: str
    detail: str = ""
    receipt: Optional[McpReceipt] = None


@dataclass
class ToolContract:
    server: str
    tool: str
    schema_hash: str
    input_schema: Mapping[str, Any]
    published_schema: Mapping[str, Any]
    annotations: Mapping[str, Any]
    server_description: str
    decl: ToolDeclaration


@dataclass
class ToolState:
    status: str
    reason: str = ""
    contract: Optional[ToolContract] = None
    observed_hash: str = ""


@dataclass
class DiscoveryReport:
    server: str
    reachable: bool
    server_info: Mapping[str, Any] = field(default_factory=dict)
    states: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    undeclared: Tuple[str, ...] = ()
    error: str = ""


def _agent_of(principal: Any) -> str:
    """The agent acting for the person: the gateway principal's client id, unless it is the contract's placeholder."""
    cid = str(getattr(principal, "client_id", "") or "")
    return "" if cid in ("", "unknown-client") else cid


def _plain(arguments: Any) -> dict:
    if not isinstance(arguments, Mapping):
        raise ValueError("arguments must be an object")
    canonical_arguments(arguments)                       # JSON only, bounded size and depth, one spelling of each name
    return {str(k): v for k, v in arguments.items()}


# ── the registry whose visibility follows the pins ──────────────────────────────────
class McpCapabilityRegistry(CapabilityRegistry):
    """A ``CapabilityRegistry`` in which a bridge tool is visible only while it is ready (pinned, unchanged, enforceable). A tool that changed,
    went missing or was never pinned is, for every caller, the same "unknown capability" as one that does not exist."""

    def __init__(self, bridge: "GovernedMcpBridge") -> None:
        super().__init__()
        self._bridge = bridge

    def _permitted(self, m, gp, authorize) -> bool:
        return self._bridge.is_ready_capability(m.name) and super()._permitted(m, gp, authorize)


class McpApprovalStore(InboxApprovalStore):
    """Exact-action approval: the approval is bound to server id + tool + the pinned schema hash + the canonical arguments (+ tenant, caller).
    Different arguments, a tool that changed, or another caller are different actions with no approval. Single use, expiring, and not
    grantable by the requester (all inherited)."""

    def __init__(self, bridge: "GovernedMcpBridge", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._bridge = bridge

    def _binding(self, request: GatewayRequest) -> Optional[dict]:
        route = self._bridge.route_of(request.capability)
        if route is None:
            return None
        server, tool = route
        pin = self._bridge.pins.get(server, tool)
        try:
            args = _plain(request.arguments)
            canon = canonical_arguments({k: v for k, v in args.items()})
        except (ValueError, IdempotencyError):
            return None
        return {"server": server, "tool": tool, "schema_hash": (pin or {}).get("schema_hash", ""), "arguments": canon,
                "arguments_sha256": J.digest(args)}

    def fingerprint_of(self, request: GatewayRequest, manifest: CapabilityManifest) -> str:
        b = self._binding(request)
        if b is None or not b["schema_hash"]:
            return "unbound:" + request.request_id          # never matches an earlier approval, never satisfied
        return J.digest({"approval": "governed-mcp/v1", "server": b["server"], "tool": b["tool"], "schema_hash": b["schema_hash"],
                         "arguments_sha256": b["arguments_sha256"], "tenant": request.principal.tenant, "subject": request.principal.subject,
                         "workspace": request.principal.effective_workspace})

    def binding_of(self, request: GatewayRequest, manifest: CapabilityManifest) -> Optional[dict]:
        b = self._binding(request)
        if b is None:
            return None
        return {**b, "arguments": clean_text(b["arguments"], 2000)}


# ── the bridge ─────────────────────────────────────────────────────────────────────
class GovernedMcpBridge:
    def __init__(self, config: McpConfig, transports: Mapping[str, McpTransport], *, journal: Optional[J.McpJournal] = None,
                 pins: Optional[PinStore] = None, policy: Optional[PolicyResolver] = None,
                 native_verifiers: Optional[Mapping[str, Callable[[Mapping[str, Any], Mapping[str, Any]], Optional[Mapping[str, Any]]]]] = None,
                 return_uses: FrozenSet[DataUse] = GATEWAY_RETURN_USES, clock: Callable[[], float] = time.time,
                 recovery_grace_s: float = 30.0, gate: Any = None, conditions: Iterable[str] = (),
                 journal_key: Optional[bytes] = None, principal_bound: Iterable[str] = (),
                 principal_transport: Optional[Callable[[str, str, str], Optional[McpTransport]]] = None) -> None:
        missing = set(config.servers) - set(transports)
        if missing:
            raise ValueError(f"no transport for server(s) {sorted(missing)}")
        self.config, self._transports = config, dict(transports)
        self.journal = journal or J.McpJournal.memory()
        self.pins = pins or PinStore()
        self._native = dict(native_verifiers or {})
        self._clock = clock
        self._return_uses = frozenset(return_uses)
        self._grace = recovery_grace_s
        # Servers whose every data call must carry the CALLING PERSON'S credential (a user-level OAuth app, e.g. HubSpot). For such a server the shared
        # transport is used for discovery and pin checks only; a call, a read-back or a recovery read goes through ``principal_transport(server, tenant,
        # subject)``, and when that returns nothing the call is refused. There is no fall-back to the shared transport or to any other person's.
        self._principal_bound = frozenset(principal_bound)
        self._principal_transport = principal_transport
        unknown = self._principal_bound - set(config.servers)
        if unknown:
            raise ValueError(f"principal_bound names unknown server(s) {sorted(unknown)}")
        self._journal_key = journal_key       # HMAC key (held by the deployment) for the fingerprints of approved values in the journal's read-back plans
        self._lock = threading.RLock()
        self._inflight: set = set()
        self._state: Dict[Tuple[str, str], ToolState] = {}
        self._by_cap: Dict[str, Tuple[str, str]] = {}
        # The policy of record is the shared provider data-use registry. ``conditions`` are what THIS DEPLOYMENT attests (never the agent);
        # a ``policy`` resolver may be injected (tests, or an embedder with its own registry) but the MCP file never supplies one.
        self._resolver: PolicyResolver = policy if policy is not None else RegistryPolicyResolver(gate, conditions=conditions)
        self._gate = gate if gate is not None else getattr(self._resolver, "gate", None)
        self.registry = McpCapabilityRegistry(self)
        for sid, srv in config.servers.items():
            for name in srv.tools:
                self._by_cap[self.capability_name(sid, name)] = (sid, name)
                self._state[(sid, name)] = ToolState(MISSING, "not discovered yet")

    # ── naming ────────────────────────────────────────────────────────────────
    @staticmethod
    def capability_name(server: str, tool: str) -> str:
        return f"mcp.{server}.{tool}"

    def route_of(self, capability: str) -> Optional[Tuple[str, str]]:
        return self._by_cap.get(capability)

    def decl(self, server: str, tool: str) -> ToolDeclaration:
        return self.config.servers[server].tools[tool]

    # ── discovery: declared tools only, as typed contracts ─────────────────────────
    def discover(self, server: Optional[str] = None) -> List[DiscoveryReport]:
        reports = []
        for sid in ([server] if server else list(self.config.servers)):
            reports.append(self._discover_one(sid))
        self._sync_registry()
        return reports

    def _discover_one(self, sid: str) -> DiscoveryReport:
        srv = self.config.servers[sid]
        try:
            disc = self._transports[sid].discover()
        except McpCallError as e:
            return DiscoveryReport(sid, False, error=clean_text(str(e), 200))
        counts: Dict[str, int] = {}
        by_name: Dict[str, Mapping[str, Any]] = {}
        for raw in disc.tools:
            name = str(raw.get("name") or "")
            counts[name] = counts.get(name, 0) + 1
            by_name.setdefault(name, raw)
        report = DiscoveryReport(sid, True, {k: clean_text(v, 100) for k, v in dict(disc.server_info).items() if isinstance(v, (str, int))})
        with self._lock:
            for name, decl in srv.tools.items():
                raw = by_name.get(name)
                if raw is None:
                    st = ToolState(MISSING, "the server does not offer this tool")
                elif counts[name] > 1:
                    st = ToolState(QUARANTINED, "the server lists this name more than once")
                else:
                    st = self._state_for(sid, decl, raw)
                self._state[(sid, name)] = st
                report.states[name] = (st.status, st.reason)
        report.undeclared = tuple(sorted(clean_text(n, 64) for n in by_name if n not in srv.tools))[:100]
        return report

    def _state_for(self, sid: str, decl: ToolDeclaration, raw: Mapping[str, Any]) -> ToolState:
        observed = schema_hash(raw)
        schema = raw.get("inputSchema") if isinstance(raw.get("inputSchema"), Mapping) else {}
        contract = ToolContract(
            server=sid, tool=decl.name, schema_hash=observed, input_schema=dict(schema),
            published_schema=schemas.merge(schema, decl.arguments_overlay),
            annotations=dict(raw.get("annotations") or {}) if isinstance(raw.get("annotations"), Mapping) else {},
            server_description=clean_text(raw.get("description") or "", 500), decl=decl)
        if decl.side_effecting and not (schemas.enforceable(schema) and schemas.enforceable(decl.arguments_overlay)):
            return ToolState(QUARANTINED, "the argument schema uses keywords that cannot be enforced here", contract, observed)
        pin = self.pins.get(sid, decl.name)
        if pin is None:
            return ToolState(UNPINNED, "no operator has pinned this tool", contract, observed)
        if pin["schema_hash"] != observed:
            return ToolState(CHANGED, "the tool's description or schema changed since it was pinned", contract, observed)
        return ToolState(READY, "", contract, observed)

    def pin(self, server: str, tool: str, *, by: str, expect_hash: Optional[str] = None) -> dict:
        """An operator's decision, after reading ``review()``: this tool, as described now, is the one to run. ``expect_hash`` ties the decision to
        what was read. Re-pinning a changed tool is how a deliberate upgrade is accepted; approvals bound to the old hash do not carry over."""
        with self._lock:
            st = self._state.get((server, tool))
            if st is None or st.contract is None:
                raise KeyError("this tool has not been discovered")
            if expect_hash is not None and expect_hash != st.observed_hash:
                raise ValueError("the tool changed since it was reviewed")
            entry = self.pins.pin(server, tool, st.observed_hash, by=by)
            self._state[(server, tool)] = self._restate(st)
        self._sync_registry()
        return entry

    def pin_declared(self, server: str, *, by: str) -> List[str]:
        out = []
        for name in self.config.servers[server].tools:
            st = self._state.get((server, name))
            if st and st.contract is not None and st.status in (UNPINNED, CHANGED):
                self.pin(server, name, by=by, expect_hash=st.observed_hash)
                out.append(name)
        return out

    def _restate(self, st: ToolState) -> ToolState:
        c = st.contract
        assert c is not None
        if c.decl.side_effecting and not (schemas.enforceable(c.input_schema) and schemas.enforceable(c.decl.arguments_overlay)):
            return st
        return ToolState(READY, "", c, st.observed_hash)

    def review(self, server: str, tool: str) -> dict:
        """What an operator reads before pinning: the observed hash, the pinned one, the server's text (cleaned, labelled untrusted) and schema."""
        st = self._state[(server, tool)]
        pin = self.pins.get(server, tool)
        c = st.contract
        return {"status": st.status, "reason": st.reason, "observed_hash": st.observed_hash, "pinned_hash": (pin or {}).get("schema_hash"),
                "untrusted_server_description": c.server_description if c else "", "annotations_claimed_by_server": dict(c.annotations) if c else {},
                "input_schema": dict(c.input_schema) if c else {}}

    def status(self, server: str, tool: str) -> str:
        return self._state[(server, tool)].status

    def is_ready_capability(self, capability: str) -> bool:
        route = self._by_cap.get(capability)
        if route is None:
            return False
        st = self._state.get(route)
        return bool(st and st.status == READY and self._policy_for(self.decl(*route)) is not None)

    # ── the gateway surface ─────────────────────────────────────────────────────
    def _sync_registry(self) -> None:
        with self._lock:
            for (sid, name), st in self._state.items():
                if st.contract is None:
                    continue
                cap = self.capability_name(sid, name)
                self.registry._manifests[cap] = self._manifest(cap, st.contract)
                self.registry._handlers[cap] = self._handler(sid, name)

    def _manifest(self, cap: str, c: ToolContract) -> CapabilityManifest:
        d = c.decl
        desc = d.description
        if d.expose_server_description and c.server_description:
            desc += " [the server's own description, unverified: " + clean_text(c.server_description, 300) + "]"
        return CapabilityManifest(
            name=cap, description=desc, kind=CapabilityKind.DIRECT, permissions=d.permissions or (cap,), risk_tier=d.tier,
            side_effecting=d.side_effecting, approval_policy=d.effective_approval, input_schema=dict(c.published_schema),
            data_classes=d.data_classes or (DataClass.INTERNAL,), idempotent=False, provider=d.provider, compensation=d.compensation,
            idempotency=d.idempotency)

    def _handler(self, server: str, tool: str) -> Callable[[GatewayRequest, object], HandlerResult]:
        def handler(request: GatewayRequest, envelope: object) -> HandlerResult:
            ctx = CallContext(tenant=request.principal.tenant, subject=request.principal.subject, workspace=request.principal.effective_workspace,
                              request_id=request.request_id, idempotency_key=request.idempotency_key or "", uses=self._return_uses,
                              agent=_agent_of(request.principal))
            return self.execute(server, tool, dict(request.arguments), ctx).as_handler_result(self.decl(server, tool))
        return handler

    def approval_store(self, **kwargs: Any) -> McpApprovalStore:
        return McpApprovalStore(self, **kwargs)

    # ── policy ───────────────────────────────────────────────────────────────
    def _policy_for(self, decl: ToolDeclaration) -> Optional[ProviderPolicy]:
        resolved = self._resolver.resolve(decl.provider, decl.provider_capability)
        return None if resolved is None else resolved.narrowed_by(frozenset(decl.permitted_uses))

    def _label_for(self, server: str, decl: ToolDeclaration, call_id: str, tenant: str) -> Optional[dict]:
        """The shared provenance label for what this call returned: the same one a native connector's data carries, plus the MCP hop."""
        if self._gate is None:
            return None
        try:
            return self._gate.tag_mcp(server, decl.provider, decl.provider_capability, None, tenant=tenant or None, ref=call_id).label.to_dict()
        except Exception:  # noqa: BLE001 - a label that cannot be made must not pass as a label; the egress side withholds untagged output
            _log.error("governed mcp: the provenance label for %s could not be made", call_id)
            return None

    # ── execution ──────────────────────────────────────────────────────────────
    def execute(self, server: str, tool: str, arguments: Mapping[str, Any], ctx: CallContext) -> ExecutionResult:
        """One governed call. Never raises for a failure of the call; a journal that cannot be written refuses the call before anything is sent."""
        call_id = "mcp_" + uuid.uuid4().hex[:16]
        started = self._clock()
        st = self._state.get((server, tool))
        decl = self.decl(server, tool)
        cap = self.capability_name(server, tool)
        uses = frozenset(ctx.uses) if ctx.uses is not None else DEFAULT_USES
        base = dict(call_id=call_id, capability=cap, server=server, tool=tool, subject=ctx.subject, tenant=ctx.tenant, request_id=ctx.request_id,
                    approval_ref=ctx.approval_ref, agent=ctx.agent)
        try:
            args = _plain(arguments)
            if "idempotency_key" in args and "idempotency_key" not in ((st.contract.input_schema.get("properties") or {}) if st and st.contract else {}):
                args.pop("idempotency_key")
            args_sha = J.digest(args)
        except (ValueError, IdempotencyError):
            args, args_sha = {}, "sha256:unbindable"
        pinned = (self.pins.get(server, tool) or {}).get("schema_hash", "")
        # a principal-bound server's write is the PERSON's: another person's identical write is neither blocked by it nor told that it exists
        dedupe = J.digest({"tenant": ctx.tenant, "server": server, "tool": tool, "args": args_sha,
                           **({"subject": ctx.subject} if server in self._principal_bound else {})})
        plan = RB.make_plan(decl.verify, args, call_id) if (decl.verify and decl.side_effecting and args_sha != "sha256:unbindable") else None
        try:
            self.journal.plan(call_id=call_id, server=server, tool=tool, capability=cap, schema_hash=pinned or (st.observed_hash if st else ""),
                              args_sha256=args_sha, dedupe_key=dedupe, side_effecting=decl.side_effecting, subject=ctx.subject, tenant=ctx.tenant,
                              request_id=ctx.request_id, idempotency_key=ctx.idempotency_key, approval_ref=ctx.approval_ref,
                              plan=RB.redact_plan(plan, self._journal_key, call_id) if plan else None)
        except Exception:  # noqa: BLE001 - nothing is sent that cannot be recorded
            _log.error("governed mcp: the journal cannot be written; %s was refused before anything was sent", cap)
            rcpt = self._receipt(**base, status="FAILED", verification="not_applicable", reason="journal_unavailable", schema_hash=pinned, args_sha256=args_sha)
            return ExecutionResult("refused", call_id, rcpt, error="mcp_journal_unavailable")

        def refuse(code: str, reason: str, *, policy: Optional[Mapping[str, Any]] = None) -> ExecutionResult:
            self.journal.outcome(call_id, "refused", reason)
            rcpt = self._finish(call_id, base, "FAILED", "not_applicable", reason, pinned, args_sha, policy=policy or {})
            return ExecutionResult("refused", call_id, rcpt, error=f"{code}")

        # 1. the provider data-use policy: unknown or prohibited is denied, before anything else is done with the tool
        decision = decide(self._policy_for(decl), uses)
        pol = {"decision": "allow" if decision.allowed else "deny", "reason": decision.reason, "provider": decl.provider,
               "provider_capability": decl.provider_capability, "requested_uses": sorted(u.value for u in uses),
               "missing": [u.value for u in decision.missing], "policy_version": decision.policy.version if decision.policy else "",
               "policy_source": decision.policy.source if decision.policy else "", "engine": dict(decision.policy.detail) if decision.policy else {}}
        if not decision.allowed:
            return refuse("mcp_policy_denied", f"policy:{decision.reason}", policy=pol)
        # 2. the tool must be ready: pinned, unchanged, enforceable
        if st is None or st.status != READY or st.contract is None:
            return refuse("mcp_tool_unavailable", f"tool_{st.status if st else 'unknown'}", policy=pol)
        if args_sha == "sha256:unbindable":
            return refuse("mcp_invalid_arguments", "arguments_not_bindable", policy=pol)
        # 3. typed arguments: the server's published contract AND the operator's overlay
        bad = schemas.problems(st.contract.input_schema, args) + schemas.problems(decl.arguments_overlay, args)
        if bad:
            return refuse("mcp_invalid_arguments", "invalid_arguments: " + "; ".join(sorted(set(bad))[:6]), policy=pol)
        # 4. an earlier identical write whose outcome nobody has established is never followed by another one
        if decl.side_effecting:
            open_call = self.journal.open_for(dedupe)
            if open_call is not None:
                return refuse("mcp_earlier_call_unresolved", f"earlier_call_open:{open_call.call_id}:{open_call.state}", policy=pol)
        # 5. a principal-bound server is called with the calling person's credential or not at all
        transport = self._transports[server]
        if server in self._principal_bound:
            transport = self._bound_transport(server, ctx.tenant, ctx.subject)
            if transport is None:
                return refuse("mcp_principal_credential_unavailable", "principal_credential_unavailable: this server is called as the person, and no credential "
                              "for them is available; no shared or other credential is used", policy=pol)
        # 6. record, then send. From the moment `sent` is written, an unanswered call is UNCERTAIN, never "failed".
        timeout = decl.timeout_s or self.config.servers[server].timeout_s
        try:
            self.journal.sent(call_id)
        except Exception:  # noqa: BLE001
            return refuse("mcp_journal_unavailable", "journal_unavailable", policy=pol)
        with self._lock:
            self._inflight.add(call_id)
        try:
            # 7. the tool is still the tool that was pinned (the server could have changed it after the approval). This is the LAST thing done
            #    before the request goes out: one list on the same connection, then the call, with nothing but the transport in between. (MCP has no
            #    conditional call, so a server that swaps its definition inside that one round trip is still only caught on the next call.)
            if decl.checks_pin_before_call:
                live = self._live_hash(server, tool, transport)
                if live != pinned:
                    with self._lock:
                        self._state[(server, tool)] = ToolState(CHANGED if live else MISSING, "changed before the call", st.contract, live or "")
                    self._sync_registry()
                    self.journal.outcome(call_id, "not_sent", "schema_changed_before_send")
                    rcpt = self._finish(call_id, base, "FAILED", "not_applicable", "schema_changed_before_call", pinned, args_sha, policy=pol)
                    return ExecutionResult("refused", call_id, rcpt, error="mcp_schema_changed")
            try:
                raw = transport.call_tool(tool, args, timeout=timeout)
            except McpCallError as e:
                return self._after_failure(call_id, base, decl, pinned, args_sha, pol, e)
            except Exception as e:  # noqa: BLE001 - an unclassified failure after the send: the outcome is unknown
                return self._after_failure(call_id, base, decl, pinned, args_sha, pol, McpCallError(type(e).__name__, sent=None))
        finally:
            with self._lock:
                self._inflight.discard(call_id)
        return self._after_answer(call_id, base, decl, st.contract, pinned, args, args_sha, pol, raw, started, ctx)

    def _bound_transport(self, server: str, tenant: str, subject: str) -> Optional[McpTransport]:
        """The transport that carries ``subject``'s own credential for a principal-bound server, or None. Never the shared transport."""
        if not (tenant and subject) or self._principal_transport is None:
            return None
        try:
            return self._principal_transport(server, tenant, subject)
        except Exception:  # noqa: BLE001 - an error resolving the person's credential is "no credential", not a reason to use another
            return None

    def _live_hash(self, server: str, tool: str, transport: Optional[McpTransport] = None) -> str:
        try:
            tools = [t for t in (transport or self._transports[server]).discover().tools if str(t.get("name") or "") == tool]
        except Exception:  # noqa: BLE001
            return ""
        return schema_hash(tools[0]) if len(tools) == 1 else ""

    def _after_failure(self, call_id, base, decl, pinned, args_sha, pol, e: McpCallError) -> ExecutionResult:
        if e.never_ran:
            kind = "rejected" if e.rejected else "not_sent"
            self.journal.outcome(call_id, kind, kind)
            rcpt = self._finish(call_id, base, "FAILED", "not_applicable", kind, pinned, args_sha, policy=pol)
            return ExecutionResult("failed", call_id, rcpt, error="mcp_server_rejected" if e.rejected else "mcp_not_sent")
        if not decl.side_effecting:
            self.journal.outcome(call_id, "server_error", "read_failed")
            rcpt = self._finish(call_id, base, "FAILED", "not_applicable", "read_failed", pinned, args_sha, policy=pol)
            return ExecutionResult("failed", call_id, rcpt, error="mcp_read_failed")
        reason = "timeout_after_send" if e.timed_out else ("oversize_answer" if e.oversize else "connection_lost_after_send")
        self.journal.outcome(call_id, "uncertain", reason)
        rcpt = self._finish(call_id, base, "UNKNOWN", "unknown", reason, pinned, args_sha, policy=pol)
        return ExecutionResult("uncertain", call_id, rcpt, error=f"mcp_outcome_uncertain call_id={call_id}")

    def _after_answer(self, call_id, base, decl, contract, pinned, args, args_sha, pol, raw, started, ctx) -> ExecutionResult:
        is_error = bool(raw.get("isError"))
        data = RB.structured(raw) if not is_error else {"error": True}
        bounded, flags, _ = bound_result(data if not is_error else {"content": raw.get("content")}, decl.max_result_bytes)
        result_sha = J.digest({"result": bounded})
        prov = Provenance(provider=decl.provider, capability=decl.provider_capability, source=f"mcp:{base['server']}/{base['tool']}",
                          permitted_uses=frozenset(self._policy_for(decl).permitted), policy_version=pol.get("policy_version", ""),
                          call_id=call_id, schema_hash=pinned, retrieved_at=self._clock(),
                          label=self._label_for(base["server"], decl, call_id, ctx.tenant)).as_dict()

        def out(extra: Optional[dict] = None) -> dict:
            return {"source": prov["source"], "trust": "untrusted_tool_output", "flags": list(flags), "content": bounded, "provenance": prov,
                    **(extra or {})}

        self.journal.outcome(call_id, "returned", "server_error" if is_error else "returned", result_sha256=result_sha, flags=flags)
        common = dict(policy=pol, provenance=prov, flags=tuple(flags), result_sha256=result_sha)
        if not decl.side_effecting:
            if is_error:
                self.journal.outcome(call_id, "server_error", "tool_reported_error")
                rcpt = self._finish(call_id, base, "FAILED", "not_applicable", "tool_reported_error", pinned, args_sha, **common)
                return ExecutionResult("failed", call_id, rcpt, error="mcp_tool_error")
            self.journal.settle(call_id, J.COMPLETED, "read")
            rcpt = self._finish(call_id, base, "SUCCEEDED", "not_applicable", "read", pinned, args_sha, **common)
            return ExecutionResult("ok", call_id, rcpt, out({"receipt": None}))
        if decl.verify is None:
            if is_error:
                self.journal.outcome(call_id, "uncertain", "server_error_without_read_back")
                rcpt = self._finish(call_id, base, "UNKNOWN", "unknown", "server_error_without_read_back", pinned, args_sha, **common)
                return ExecutionResult("uncertain", call_id, rcpt, error=f"mcp_outcome_uncertain call_id={call_id}")
            self.journal.settle(call_id, J.COMPLETED, "accepted_unverified")
            rcpt = self._finish(call_id, base, "SUCCEEDED", "not_configured", "no read-back is configured for this tool", pinned, args_sha, **common)
            return ExecutionResult("ok", call_id, rcpt, out())
        # a write: the answer is a claim; the read-back decides
        rec = self.journal.get(call_id)
        plan = RB.complete_plan(rec.plan or {}, args, data if isinstance(data, Mapping) else None, call_id) if rec and rec.plan else None
        rb = self._read_back(plan, base, call_id, decl)
        self.journal.readback(call_id, status=rb.status, attempts=rb.attempts, observed_sha256=rb.observed_sha256, authoritative=rb.authoritative,
                              independence=rb.independence, detail=rb.detail)
        irc = rb.integration_receipt.digest() if rb.integration_receipt is not None else ""
        if rb.confirmed:
            note = "effect observed by read-back" + ("; the server had reported an error" if is_error else "")
            rcpt = self._finish(call_id, base, "SUCCEEDED", "verified", note, pinned, args_sha, independence=rb.independence, integration_receipt=irc, **common)
            return ExecutionResult("ok", call_id, rcpt, out())
        if rb.status == RB.CONFLICT or (rb.status == RB.ABSENT and rb.authoritative and not is_error):
            self.journal.settle(call_id, J.REFUTED if rb.status == RB.CONFLICT else J.FAILED, "read-back contradicts the server's answer")
            rcpt = self._finish(call_id, base, "HELD", "refuted", "the read-back contradicts the server's claim of success", pinned, args_sha,
                                independence=rb.independence, **common)
            return ExecutionResult("held", call_id, rcpt, error=f"mcp_verification_failed call_id={call_id}")
        if rb.status == RB.ABSENT and rb.authoritative:                 # the server said error and an authoritative read shows nothing
            rcpt = self._finish(call_id, base, "FAILED", "verified", "confirmed not executed (authoritative read-back)", pinned, args_sha,
                                independence=rb.independence, **common)
            return ExecutionResult("failed", call_id, rcpt, error="mcp_tool_error")
        if is_error:
            self.journal.outcome(call_id, "uncertain", "server_error_and_no_conclusive_read_back")
        rcpt = self._finish(call_id, base, "HELD" if not is_error else "UNKNOWN", "unverified" if not is_error else "unknown",
                            f"read-back inconclusive: {rb.detail}", pinned, args_sha, independence=rb.independence, **common)
        return ExecutionResult("uncertain" if is_error else "held", call_id, rcpt,
                               error=(f"mcp_outcome_uncertain call_id={call_id}" if is_error else f"mcp_unverified call_id={call_id}"))

    # ── read-back ─────────────────────────────────────────────────────────────
    def _observer(self, plan: Mapping[str, Any], server: str, tenant: str = "", subject: str = "") -> Tuple[Callable[[], Optional[Mapping[str, Any]]], str]:
        if plan.get("native"):
            fn = self._native.get(plan["native"])
            if fn is None:
                raise LookupError("native verifier not registered")
            return (lambda: fn(plan.get("lookup_args") or {}, plan.get("expected") or {})), "native"
        target = plan.get("server") or server
        tool = plan["tool"]
        indep = "other_server" if target != server else "same_server_read_tool"

        def observe() -> Optional[Mapping[str, Any]]:
            return self._read(target, tool, plan.get("lookup_args") or {}, tenant, subject)
        return observe, indep

    def _read(self, server: str, tool: str, args: Mapping[str, Any], tenant: str = "", subject: str = "") -> Optional[Mapping[str, Any]]:
        """A declared READ tool called for a read-back: it must be ready and its provider policy must permit operational use."""
        st = self._state.get((server, tool))
        decl = self.decl(server, tool)
        if st is None or st.status != READY or st.contract is None or decl.side_effecting:
            raise RuntimeError("read tool not ready")
        if not decide(self._policy_for(decl), (DataUse.OPERATIONAL,)).allowed:
            raise PermissionError("policy_denied")
        if schemas.problems(st.contract.input_schema, args) or schemas.problems(decl.arguments_overlay, args):
            raise ValueError("invalid read-back arguments")
        transport = self._transports[server]
        if server in self._principal_bound:                                  # the read-back is the person's read too, with the person's credential
            transport = self._bound_transport(server, tenant, subject)
            if transport is None:
                raise PermissionError("no credential for the calling person; read-back is not attempted with another")
        raw = transport.call_tool(tool, dict(args), timeout=decl.timeout_s or self.config.servers[server].timeout_s)
        if raw.get("isError"):
            raise RuntimeError("read tool reported an error")               # "could not read" is never "absent"
        data = RB.structured(raw)
        return data if data not in ({}, [], None, "") and data != {"text": ""} else None

    def _read_back(self, plan: Optional[Mapping[str, Any]], base: Mapping[str, Any], call_id: str, decl: ToolDeclaration, *, recovery: bool = False) -> RB.ReadBackResult:
        if not plan:
            return RB.ReadBackResult(RB.UNREADABLE, 0, detail="no read-back plan")
        try:
            observe, independence = self._observer(plan, base["server"], base.get("tenant", ""), base.get("subject", ""))
        except Exception:  # noqa: BLE001
            return RB.ReadBackResult(RB.UNREADABLE, 0, detail="the verifier is not available")
        return RB.run_read_back(plan, observe, call_id=call_id, capability=base["capability"], independence=independence, key=self._journal_key)

    # ── receipts ──────────────────────────────────────────────────────────────
    def _receipt(self, *, call_id, capability, server, tool, subject, tenant, request_id, approval_ref, status, verification, reason, schema_hash,
                 args_sha256, result_sha256="", flags=(), independence="", policy=None, provenance=None, integration_receipt="", recovered=False,
                 agent="") -> McpReceipt:
        return McpReceipt(receipt_id="rcpt_" + uuid.uuid4().hex[:12], call_id=call_id, capability=capability, server=server, tool=tool, status=status,
                          verification=verification, reason=reason, schema_hash=schema_hash, args_sha256=args_sha256, result_sha256=result_sha256,
                          flags=tuple(flags), independence=independence, request_id=request_id, subject=subject, tenant=tenant,
                          approval_ref=approval_ref, policy=policy or {}, provenance=provenance or {}, integration_receipt=integration_receipt,
                          recovered=recovered, at=self._clock(), agent=agent)

    def _finish(self, call_id: str, base: Mapping[str, Any], status: str, verification: str, reason: str, schema_hash_: str, args_sha: str,
                **kw: Any) -> McpReceipt:
        rcpt = self._receipt(**base, status=status, verification=verification, reason=reason, schema_hash=schema_hash_, args_sha256=args_sha, **kw)
        try:
            self.journal.receipt(call_id, rcpt.to_dict())
        except Exception:  # noqa: BLE001 - the call has happened; its receipt is returned even if it cannot be filed
            _log.error("governed mcp: the receipt of %s could not be journaled", call_id)
        return rcpt

    # ── recovery from an uncertain outcome ────────────────────────────────────────
    def recover_all(self, *, force: bool = False) -> List[RecoveryResult]:
        """On start-up (``force=True``: this process is the only writer) or on a schedule: look at every call that was planned or sent and not settled."""
        return [self.recover_call(r.call_id, force=force) for r in self.journal.unresolved()]

    def recover_call(self, call_id: str, *, force: bool = False) -> RecoveryResult:
        """Find out what an uncertain call did, WITHOUT sending it again: a call that was never sent is closed; one that was sent is read back
        (a declared read tool, another server or a native verifier). Only a confirmed effect or an authoritative absence settles it; anything
        else stays open (an identical call stays blocked) until a person resolves it with evidence (``resolve``)."""
        rec = self.journal.get(call_id)
        if rec is None:
            raise KeyError("unknown call")
        if rec.state in J.TERMINAL_STATES:
            return RecoveryResult(call_id, "already_settled", rec.state, "settled")
        with self._lock:
            live = call_id in self._inflight
        if rec.state == J.SENT and live:
            return RecoveryResult(call_id, "unknown", rec.state, "the call is still in flight in this process")
        if rec.state == J.SENT and not force and self._clock() - rec.sent_at < self._grace:
            return RecoveryResult(call_id, "unknown", rec.state, "too soon: the call may still be in flight")
        base = dict(call_id=call_id, capability=rec.capability, server=rec.server, tool=rec.tool, subject=rec.subject, tenant=rec.tenant,
                    request_id=rec.request_id, approval_ref=rec.approval_ref)
        if rec.state == J.PLANNED:
            self.journal.outcome(call_id, "not_sent", "the process ended before the request was sent")
            r = self._finish(call_id, base, "FAILED", "not_applicable", "never sent (the process ended first)", rec.schema_hash, rec.args_sha256, recovered=True)
            return RecoveryResult(call_id, "not_sent", J.FAILED, "never sent", r)
        if rec.state == J.SENT:
            self.journal.outcome(call_id, "uncertain", "the process ended after the request was sent")
        decl = self.decl(rec.server, rec.tool)
        rb = self._read_back(rec.plan, base, call_id, decl, recovery=True)
        self.journal.readback(call_id, status=rb.status, attempts=rb.attempts, observed_sha256=rb.observed_sha256, authoritative=rb.authoritative,
                              independence=rb.independence, detail=rb.detail, recovery=True)
        after = self.journal.get(call_id)
        common = dict(independence=rb.independence, recovered=True)
        if rb.confirmed:
            irc = rb.integration_receipt.digest() if rb.integration_receipt is not None else ""
            r = self._finish(call_id, base, "SUCCEEDED", "verified", "recovered: the effect was observed by read-back, not sent again", rec.schema_hash,
                             rec.args_sha256, integration_receipt=irc, **common)
            return RecoveryResult(call_id, "confirmed_executed", after.state, rb.detail, r)
        if after.state == J.FAILED:
            r = self._finish(call_id, base, "FAILED", "verified", "recovered: authoritative read-back shows it was not executed", rec.schema_hash,
                             rec.args_sha256, **common)
            return RecoveryResult(call_id, "confirmed_not_executed", after.state, rb.detail, r)
        if after.state == J.REFUTED:
            self._finish(call_id, base, "HELD", "refuted", "recovered: the effect exists with different values", rec.schema_hash, rec.args_sha256, **common)
        return RecoveryResult(call_id, "unknown", after.state, rb.detail)

    def resolve(self, call_id: str, *, executed: bool, evidence: Mapping[str, Any], actor: str, reason: str) -> RecoveryResult:
        """A named person settles an open call with evidence (the same evidence rules as the gateway's ``reconcile_call``)."""
        from agentic_os.mission.reconcile import ReconciliationError, validate_evidence  # noqa: PLC0415
        ev = validate_evidence(dict(evidence))
        if not str(actor).strip() or len(str(reason).strip()) < 8:
            raise ReconciliationError("the person resolving must be named and give a reason")
        rec = self.journal.get(call_id)
        if rec is None or not rec.is_open and rec.state != J.PLANNED:
            raise ReconciliationError("this call is not open")
        self.journal.resolve(call_id, executed=executed, evidence=ev, actor=str(actor).strip(), reason=str(reason).strip())
        base = dict(call_id=call_id, capability=rec.capability, server=rec.server, tool=rec.tool, subject=rec.subject, tenant=rec.tenant,
                    request_id=rec.request_id, approval_ref=rec.approval_ref)
        r = self._finish(call_id, base, "SUCCEEDED" if executed else "FAILED", "verified", f"resolved by {str(actor).strip()} with evidence", rec.schema_hash,
                         rec.args_sha256, recovered=True)
        return RecoveryResult(call_id, "confirmed_executed" if executed else "confirmed_not_executed", self.journal.get(call_id).state, "resolved manually", r)

    # ── the reconciliation supervisor's probe ──────────────────────────────────────
    def probe(self, ctx: Any) -> Any:
        """A ``mission.probes`` adapter: ``ProbeRegistry.register("mcp.*", bridge.probe, bridge.qualification(...))``. It looks the call up in
        the journal by the gateway reservation's capability and idempotency key and runs the read-back. It never sends anything."""
        from agentic_os.mission.probes import ProbeOutcome, ProbeResult  # noqa: PLC0415
        meta = (ctx.lease or {}).get("meta") or {}
        rec = self.journal.find(str(meta.get("capability", "")), str(meta.get("idempotency_key", "")))
        if rec is None:
            return ProbeResult(ProbeOutcome.UNSUPPORTED, detail="no journal record of this call")
        try:
            res = self.recover_call(rec.call_id)
        except Exception:  # noqa: BLE001
            return ProbeResult(ProbeOutcome.TRANSIENT_ERROR, detail="the read-back failed")
        evidence = {"kind": "provider_record", "reference": f"governed-mcp read-back of call {rec.call_id}"}
        if res.outcome == "confirmed_executed":
            return ProbeResult(ProbeOutcome.CONFIRMED_EXECUTED, evidence=evidence, observed_at=self._clock(), detail=res.detail)
        if res.outcome in ("confirmed_not_executed", "not_sent"):
            return ProbeResult(ProbeOutcome.CONFIRMED_NOT_EXECUTED, evidence=evidence, observed_at=self._clock(), authoritative_negative=True, detail=res.detail)
        return ProbeResult(ProbeOutcome.INCONCLUSIVE, detail=res.detail)
