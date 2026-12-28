"""Operator-declared MCP servers and tools (``governed-mcp/v1``).

The risk class of a tool is written HERE, by a person who read what the server does. A server's own hints (``readOnlyHint`` and every
other annotation) are carried as information and never decide a tier, a side-effect classification, an approval or a verifier. A tool the
file does not name is not offered. Credentials never appear in the file: a transport value is a ``${secret:...}`` reference that the
embedder resolves, and a literal in a credential-looking field is refused when the file is loaded.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, FrozenSet, Mapping, Optional, Tuple

from agentic_os.agent_gateway.contracts import ApprovalPolicy, DataClass, RiskTier

from .policy import parse_uses

CONFIG_VERSION = "governed-mcp/v1"
_SERVER_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
_SECRETISH = re.compile(r"(secret|token|password|passwd|api[_-]?key|authorization|credential|private[_-]?key)", re.I)
_REF = re.compile(r"^\$\{secret:[A-Za-z0-9_./:-]{1,120}\}$")
_BEARER_REF = re.compile(r"^Bearer \$\{secret:[A-Za-z0-9_./:-]{1,120}\}$")
_TIERS = {"read": RiskTier.READ, "bounded_write": RiskTier.BOUNDED_WRITE, "consequential": RiskTier.CONSEQUENTIAL, "critical": RiskTier.CRITICAL}
_IDEMPOTENCY = ("", "none", "provider-enforced", "marker-reconciled")


class ConfigError(ValueError):
    """The declaration is unsafe or incomplete. Nothing is served from a file that raises this."""


@dataclass(frozen=True)
class ReadBackSpec:
    """How the effect of a write is observed independently of the write's own answer.

    ``tool``: a declared read tool of the server (``server`` names another declared server) called with ``arguments``; or ``native``: the name of a
    verifier the embedder registered (for example a connector). ``expect`` maps a dotted path in the read result to the value the write was asked
    to produce. Values are literals or references: ``$args.x`` (what the approved call asked for), ``$result.x`` (what the write answered, used
    ONLY to locate the object, never as the thing compared), ``$call_id``. ``authoritative_absence`` says the read is strongly consistent, so an
    absent object proves the write did not happen; otherwise absence is only "not observed"."""
    tool: str = ""
    native: str = ""
    server: str = ""
    arguments: Mapping[str, Any] = field(default_factory=dict)
    expect: Mapping[str, Any] = field(default_factory=dict)
    authoritative_absence: bool = False
    attempts: int = 2
    delay_s: float = 0.0


@dataclass(frozen=True)
class ToolDeclaration:
    name: str
    tier: RiskTier
    description: str
    permissions: Tuple[str, ...] = ()
    data_classes: Tuple[DataClass, ...] = ()
    approval: Optional[ApprovalPolicy] = None
    arguments_overlay: Mapping[str, Any] = field(default_factory=dict)
    idempotency: str = ""
    verify: Optional[ReadBackSpec] = None
    accept_unverified: bool = False
    compensation: str = ""
    irreversible: str = ""
    timeout_s: Optional[float] = None
    max_result_bytes: int = 64 * 1024
    pin_check: str = ""                    # "" = "always" for a side-effecting tool, "never" for a read; "always" / "never" override
    expose_server_description: bool = False
    provider: str = ""                     # the provider this tool reaches (the key the shared capability registry's policy is looked up by)
    provider_capability: str = ""          # the provider capability it exercises, e.g. "billing.payout.read"
    permitted_uses: FrozenSet = frozenset()   # data uses the operator permits; narrows, never widens, what a registry policy allows
    policy_version: str = ""

    @property
    def side_effecting(self) -> bool:
        return self.tier is not RiskTier.READ

    @property
    def effective_approval(self) -> ApprovalPolicy:
        """Every write needs a human unless the file says ``if_policy`` for a BOUNDED_WRITE: the gateway's own default for that tier
        (IF_POLICY) auto-runs in an open-core deployment, which a third-party tool must not inherit."""
        if self.approval is not None:
            return self.approval
        if self.tier is RiskTier.READ:
            return ApprovalPolicy.AUTO
        return ApprovalPolicy.MANDATORY if self.tier is RiskTier.CRITICAL else ApprovalPolicy.REQUIRED

    @property
    def checks_pin_before_call(self) -> bool:
        return (self.pin_check or ("always" if self.side_effecting else "never")) == "always"


@dataclass(frozen=True)
class ServerDeclaration:
    id: str
    transport: Mapping[str, Any]
    tools: Mapping[str, ToolDeclaration]
    timeout_s: float = 30.0
    max_response_bytes: int = 1_000_000
    note: str = ""
    provider: str = ""


@dataclass(frozen=True)
class McpConfig:
    servers: Mapping[str, ServerDeclaration]


def _tier(raw: Any, where: str) -> RiskTier:
    try:
        return _TIERS[str(raw).strip().lower()]
    except KeyError:
        raise ConfigError(f"{where}: tier must be one of {sorted(_TIERS)}") from None


def _walk_keys(value: Any):
    if isinstance(value, Mapping):
        for k, v in value.items():
            yield str(k)
            yield from _walk_keys(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _walk_keys(v)


def _readback(raw: Mapping[str, Any], where: str) -> ReadBackSpec:
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{where}: verify must be a mapping")
    if bool(raw.get("tool")) == bool(raw.get("native")):
        raise ConfigError(f"{where}: verify needs exactly one of 'tool' (a declared read tool) or 'native' (a registered verifier)")
    expect = raw.get("expect") or {}
    if not isinstance(expect, Mapping) or not expect:
        raise ConfigError(f"{where}: verify.expect is required: say which fields prove the effect")
    from .readback import SECRETISH  # noqa: PLC0415
    bad = sorted(k for k in _walk_keys(raw.get("arguments") or {}) if SECRETISH.search(k))
    if bad:
        raise ConfigError(f"{where}: verify.arguments are stored in clear in the journal to find the object after a crash; {bad} look like secrets or card/bank data")
    attempts = int(raw.get("attempts", 2))
    if not 1 <= attempts <= 10:
        raise ConfigError(f"{where}: verify.attempts must be 1..10")
    return ReadBackSpec(tool=str(raw.get("tool", "")), native=str(raw.get("native", "")), server=str(raw.get("server", "")),
                        arguments=dict(raw.get("arguments") or {}), expect=dict(expect),
                        authoritative_absence=bool(raw.get("authoritative_absence", False)), attempts=attempts,
                        delay_s=float(raw.get("delay_s", 0.0)))


def _tool(name: str, raw: Mapping[str, Any], where: str, server_provider: str = "") -> ToolDeclaration:
    if not _TOOL_NAME.fullmatch(name):
        raise ConfigError(f"{where}: tool name {name!r} is not a plain token")
    if "tier" not in raw:
        raise ConfigError(f"{where}: a tier is required (a tool nobody classified is not offered)")
    tier = _tier(raw["tier"], where)
    if "side_effecting" in raw and bool(raw["side_effecting"]) != (tier is not RiskTier.READ):
        raise ConfigError(f"{where}: side_effecting disagrees with tier {raw['tier']!r}")
    approval = None
    if raw.get("approval"):
        try:
            approval = ApprovalPolicy(str(raw["approval"]))
        except ValueError:
            raise ConfigError(f"{where}: approval must be one of {[a.value for a in ApprovalPolicy]}") from None
        if tier is not RiskTier.READ and approval is ApprovalPolicy.AUTO:
            raise ConfigError(f"{where}: a write never runs without approval")
        if approval is ApprovalPolicy.IF_POLICY and tier is not RiskTier.BOUNDED_WRITE:
            raise ConfigError(f"{where}: if_policy is allowed for bounded_write only")
    idem = str(raw.get("idempotency", ""))
    if idem not in _IDEMPOTENCY:
        raise ConfigError(f"{where}: idempotency must be one of {list(_IDEMPOTENCY)}")
    try:
        data_classes = tuple(DataClass(str(c)) for c in raw.get("data_classes", ()))
    except ValueError as e:
        raise ConfigError(f"{where}: {e}") from None
    verify = _readback(raw["verify"], where) if raw.get("verify") else None
    provider = str(raw.get("provider") or server_provider).strip()
    provider_capability = str(raw.get("provider_capability", "")).strip()
    policy = raw.get("policy") or {}
    if not provider or not provider_capability:
        raise ConfigError(f"{where}: provider and provider_capability are required: every tool resolves to a declared provider capability, or it is not offered")
    try:
        permitted = parse_uses(policy.get("permitted_uses", ()), f"{where}.policy.permitted_uses")
    except ValueError as e:
        raise ConfigError(str(e)) from None
    if not permitted:
        raise ConfigError(f"{where}: policy.permitted_uses is required and not empty: a use that is not named is not permitted")
    decl = ToolDeclaration(
        name=name, tier=tier, description=str(raw.get("description") or "").strip(), permissions=tuple(str(p) for p in raw.get("permissions", ())),
        data_classes=data_classes, approval=approval, arguments_overlay=dict(raw.get("arguments_overlay") or {}), idempotency=idem, verify=verify,
        accept_unverified=bool(raw.get("accept_unverified", False)), compensation=str(raw.get("compensation", "")),
        irreversible=str(raw.get("irreversible", "")).strip(), timeout_s=float(raw["timeout_s"]) if raw.get("timeout_s") else None,
        max_result_bytes=int(raw.get("max_result_bytes", 64 * 1024)), pin_check=str(raw.get("pin_check", "")),
        expose_server_description=bool(raw.get("expose_server_description", False)), provider=provider,
        provider_capability=provider_capability, permitted_uses=permitted, policy_version=str(policy.get("version", "")))
    if not decl.description:
        raise ConfigError(f"{where}: an operator-written description is required (the server's own text is not shown to agents by default)")
    if decl.side_effecting:
        if verify is None and not decl.accept_unverified:
            raise ConfigError(f"{where}: a write needs 'verify' (an independent read-back) or an explicit accept_unverified: true")
        if decl.tier >= RiskTier.CONSEQUENTIAL and verify is None:
            raise ConfigError(f"{where}: a {raw['tier']} write cannot be accepted unverified")
        if not decl.compensation and not decl.irreversible:
            raise ConfigError(f"{where}: a write declares 'compensation' (the capability that reverses it) or 'irreversible' (why it cannot be)")
    return decl


def _check_transport(transport: Mapping[str, Any], where: str) -> None:
    kind = transport.get("kind")
    if kind == "stdio":
        if not isinstance(transport.get("command"), (list, tuple)) or not transport["command"]:
            raise ConfigError(f"{where}: stdio transport needs a command list")
    elif kind == "http":
        url = str(transport.get("url", ""))
        if not url.startswith("https://") and not url.startswith("http://127.0.0.1"):
            raise ConfigError(f"{where}: an http transport must be https (or loopback)")
    else:
        raise ConfigError(f"{where}: transport.kind must be 'stdio' or 'http'")
    for section in ("env", "headers"):
        for k, v in (transport.get(section) or {}).items():
            if _SECRETISH.search(str(k)) and not (_REF.match(str(v)) or _BEARER_REF.match(str(v)) or str(v).lower() in ("true", "false")):
                raise ConfigError(f"{where}: {section}.{k} looks like a credential and is not a ${{secret:...}} reference")


def parse_config(data: Mapping[str, Any]) -> McpConfig:
    if not isinstance(data, Mapping) or data.get("version") != CONFIG_VERSION:
        raise ConfigError(f"version must be {CONFIG_VERSION!r}")
    servers: dict = {}
    for sid, raw in (data.get("servers") or {}).items():
        where = f"servers.{sid}"
        if not _SERVER_ID.match(str(sid)):
            raise ConfigError(f"{where}: server id must match {_SERVER_ID.pattern}")
        transport = dict(raw.get("transport") or {})
        _check_transport(transport, where)
        tools = {name: _tool(str(name), t or {}, f"{where}.tools.{name}", str(raw.get("provider", ""))) for name, t in (raw.get("tools") or {}).items()}
        if not tools:
            raise ConfigError(f"{where}: no tools declared (nothing would be offered)")
        servers[sid] = ServerDeclaration(id=sid, transport=transport, tools=tools, timeout_s=float(raw.get("timeout_s", 30.0)),
                                         max_response_bytes=int(raw.get("max_response_bytes", 1_000_000)), note=str(raw.get("note", "")),
                                         provider=str(raw.get("provider", "")))
    for sid, srv in servers.items():
        for t in srv.tools.values():
            if t.verify and t.verify.tool:
                other = servers.get(t.verify.server or sid)
                target = other.tools.get(t.verify.tool) if other else None
                if target is None or target.side_effecting:
                    raise ConfigError(f"servers.{sid}.tools.{t.name}: verify.tool must be a declared READ tool")
    return McpConfig(servers)


def load_config(path: "str | Path") -> McpConfig:
    """Read a ``governed-mcp/v1`` file (YAML or, for ``.json``, JSON)."""
    location = Path(path)
    text = location.read_text(encoding="utf-8")
    if location.suffix == ".json":
        return parse_config(json.loads(text))
    import yaml  # noqa: PLC0415
    return parse_config(yaml.safe_load(text))


def resolve_secrets(transport: Mapping[str, Any], resolver: Callable[[str], str]) -> dict:
    """The transport with each ``${secret:ref}`` replaced by ``resolver(ref)``. Only the embedder's resolver ever sees a value."""
    def sub(v: Any) -> Any:
        if isinstance(v, str):
            return re.sub(r"\$\{secret:([^}]+)\}", lambda m: resolver(m.group(1)), v)
        if isinstance(v, Mapping):
            return {k: sub(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [sub(x) for x in v]
        return v
    return sub(dict(transport))
