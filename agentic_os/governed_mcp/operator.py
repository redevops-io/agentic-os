"""Mission runtime access to governed MCP tools: a standard Operator (``mission/operator_sdk.py``), nothing new to orchestrate.

Each ready tool becomes a capability ``mcp.<server>.<tool>`` with the tier, approval requirement, idempotency class, compensation or
irreversibility note the OPERATOR declared. The runtime does what it does for every operator: it parks a side-effecting node for a human,
binds the approval to the inputs digest, hands the handler ``_approval`` only after a grant, parks the mission in WAITING_RECONCILIATION when
the handler raises an ambiguous error, and hands the unknown outcome to the reconciliation supervisor, whose probe is ``bridge.probe``.

The handler adds the bridge's own checks (provider policy, pin, schema, read-back, receipts); it refuses to act without a runtime-delivered
approval, and the runtime's underscore-prefixed keys (``_approval``, ``_mission``, ``_exec_auth``, ...) never reach a server.
"""
from __future__ import annotations

from weakref import WeakKeyDictionary
from types import FunctionType
from typing import Any, Callable, FrozenSet, Optional

from agentic_os.agent_gateway.contracts import ApprovalPolicy
from agentic_os.mission.operator_sdk import CURRENT_IDEMPOTENCY_KEY, Operator, capability, pending_approval

from .bridge import READY, CallContext, GovernedMcpBridge
from .config import ToolDeclaration
from .policy import DEFAULT_USES, DataUse



class McpOutcomeUnknown(TimeoutError):
    """Raised for a call whose effect may exist and is not established: the runtime parks the node for reconciliation instead of retrying it."""


def _strip(inputs: dict) -> dict:
    """The runtime delivers its own keys (``_approval``, ``_mission``, ``_node``, ``_exec_auth``, ...) next to the inputs: every name that starts
    with an underscore is the runtime's, and none of them is forwarded to a server."""
    return {k: v for k, v in inputs.items() if not str(k).startswith("_")}


_bridge_handlers = WeakKeyDictionary()


def is_bridge_handler(handler, capability_name: str) -> bool:
    """Only functions made by this factory for this capability own the bridge's read-back."""
    return type(handler) is FunctionType and _bridge_handlers.get(handler) == capability_name


def _handler(bridge: GovernedMcpBridge, server: str, tool: str, decl: ToolDeclaration, uses: FrozenSet[DataUse]) -> Callable[[dict], dict]:
    """A one-parameter handler: the Operator passes a second argument (redeemed secrets) to any handler that declares one."""
    cap = bridge.capability_name(server, tool)
    done = f"{cap}:done"

    def handler(inputs: dict) -> dict:
        approval = inputs.get("_approval")
        approved = isinstance(approval, dict) and approval.get("approved") is True
        if decl.side_effecting and not approved:
            return pending_approval(cap, executed=False)                  # staged only: a write acts after a runtime-delivered approval
        ctx = CallContext(subject=f"mission:{inputs.get('_mission', '')}", request_id=str(inputs.get("_node") or ""),
                          idempotency_key=CURRENT_IDEMPOTENCY_KEY.get(),
                          approval_ref=str((approval or {}).get("approver") or (approval or {}).get("id") or "") if approved else "", uses=uses)
        res = bridge.execute(server, tool, _strip(inputs), ctx)
        if res.status in ("uncertain", "held"):
            raise McpOutcomeUnknown(res.error)
        if not res.ok:
            return {"status": "failed", "executed": False, "error": res.error, "call_id": res.call_id}
        return {done: True, "status": "ok", "executed": bool(decl.side_effecting), "call_id": res.call_id,
                "result": (res.output or {}).get("content"), "provenance": (res.output or {}).get("provenance"),
                "receipt": res.receipt.to_dict()}
    _bridge_handlers[handler] = cap
    return handler


def build_operator(bridge: GovernedMcpBridge, name: str = "governed-mcp", *, uses: FrozenSet[DataUse] = DEFAULT_USES) -> Operator:
    """An Operator over the tools that are READY now (pinned, unchanged, enforceable). Build it after ``bridge.discover()`` and the operator's pins.
    ``uses`` is what the mission does with the data (default: operational use inside the mission only)."""
    caps = []
    for (sid, tool), st in sorted(bridge._state.items()):
        if st.status != READY:
            continue
        decl = bridge.decl(sid, tool)
        cap = bridge.capability_name(sid, tool)
        done = f"{cap}:done"
        extra: dict[str, Any] = {}
        if decl.side_effecting:
            if decl.compensation:
                extra["compensation"] = {"supported": True, "capability": decl.compensation, "reversibility": "REVERSIBLE_EXPLICIT"}
            else:
                extra["irreversible"] = decl.irreversible
        caps.append(capability(
            cap, _handler(bridge, sid, tool, decl, uses), provides=[done], outputs={done: "bool"}, side_effecting=decl.side_effecting,
            approval_required=decl.effective_approval in (ApprovalPolicy.REQUIRED, ApprovalPolicy.MANDATORY),
            permissions=list(decl.permissions) or [cap], deterministic=False, estimated_value="high" if decl.side_effecting else "low",
            data_classifications=[c.value for c in decl.data_classes], isolation_class="external-provider",
            idempotency=decl.idempotency, **extra))
    return Operator(name, caps)


def qualification(bridge: GovernedMcpBridge, server: str, tool: str, *, visibility_window_s: Optional[float] = None):
    """The probe qualification of one tool, from what the operator declared about its read-back: an absence is conclusive only when declared."""
    from agentic_os.mission.probes import Qualification  # noqa: PLC0415
    verify = bridge.decl(server, tool).verify
    strong = bool(verify and verify.authoritative_absence)
    return Qualification(f"governed-mcp:{server}.{tool}", eventually_consistent=not strong, visibility_window_s=visibility_window_s,
                         authoritative_negative=strong, supports_lookup=verify is not None)


def register_probes(bridge: GovernedMcpBridge, registry: Any) -> int:
    """Register ``bridge.probe`` for every side-effecting tool that has a read-back, with the qualification the operator declared."""
    n = 0
    for sid, srv in bridge.config.servers.items():
        for tool, decl in srv.tools.items():
            if decl.side_effecting and decl.verify is not None:
                registry.register(bridge.capability_name(sid, tool), bridge.probe, qualification(bridge, sid, tool))
                n += 1
    return n
