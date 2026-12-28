"""W4 — run a ConnectPlan: connect providers, run a governed test Mission, then EXPLAIN.

Ports and adapters. This module defines the :class:`AdapterPort` it needs
(``capabilities / connect / execute / observe / health``) and drives a
:class:`~agentic_os.integrations.connect_plan.ConnectPlan` through it. Any
``redevops-connectors`` ``IntegrationAdapter`` satisfies the port *structurally*, so
agentic-os takes **no hard dependency** on the connector package — it is an optional
runtime plugin, not part of the base install (the plan's "provider dependencies install
on demand").

Every **write** step runs under a content-addressed :class:`GovernedEnvelope`; the adapter
refuses a write with no envelope present. This is the authority *carrier* — the full
membrane binding / verification plane wraps it upstream when the live path is wired; here
the run is exercised against a paper adapter with no live call.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Tuple

from runtime_contracts.canonical import content_hash

from .connect_plan import ConnectPlan


class AdapterPort(Protocol):
    """The provider surface the runner needs. Structurally identical to
    ``redevops_connectors.IntegrationAdapter`` — duck-typed so no import couples the two.
    Results are read by attribute (``.ok`` / ``.provider_object_id`` / ``.found`` /
    ``.connected``), so any shape carrying them works."""

    provider: str

    def capabilities(self) -> Tuple[Any, ...]: ...
    def connect(self, config: Mapping[str, Any], credential_ref: str) -> Any: ...
    def execute(self, capability: str, request: Mapping[str, Any], envelope: Optional[object]) -> Any: ...
    def observe(self, resource_ref: str) -> Any: ...
    def health(self) -> Any: ...


@dataclass
class AdapterRegistry:
    """Provider id → adapter instance. Populated at runtime with real (or paper) adapters."""

    _by_provider: Dict[str, AdapterPort] = field(default_factory=dict)

    def __post_init__(self) -> None:
        given, self._by_provider = dict(self._by_provider), {}
        for adapter in given.values():                  # adapters handed to the constructor get the same treatment as register()
            self.register(adapter)

    def register(self, adapter: AdapterPort) -> "AdapterRegistry":
        """Register ``adapter`` for its provider. Default-deny for money: an adapter is registered behind :class:`RefundRefusingAdapter`
        when its provider is a known unhardened one (Polar), when its capabilities cannot be read, or when it advertises a money-moving
        capability (``billing.refund.*``, ``billing.credit_note.*``, ``payments.refund.*``, or one marked ``money``) and is not a hardened
        refund adapter of a provider on the allow-list (``HARDENED_REFUND_PROVIDERS``: its name alone never exempts it, see
        :func:`_is_hardened_refund_adapter`). Holding the registry never lets anyone refund through an unhardened adapter (the kernel
        refuses those refunds too)."""
        if not isinstance(adapter, RefundRefusingAdapter) and _needs_refund_wrapper(adapter):
            adapter = RefundRefusingAdapter(adapter)
        self._by_provider[adapter.provider] = adapter
        return self

    def get(self, provider: str) -> Optional[AdapterPort]:
        return self._by_provider.get(provider)

    def providers(self) -> Tuple[str, ...]:
        return tuple(sorted(self._by_provider))


@dataclass(frozen=True)
class _RefusedResult:
    ok: bool
    capability: str
    data: Mapping[str, Any] = field(default_factory=dict)
    provider_object_id: str = ""
    error: str = ""
    retryable: bool = False


#: capabilities under these prefixes move money back to a customer (refunds, credit notes): refused at the port for any adapter that is
#: not a hardened refund adapter. A capability object that says ``money=True`` / ``moves_money=True`` counts too.
MONEY_CAPABILITY_PREFIXES = ("billing.refund.", "billing.credit_note.", "payments.refund.")


def _normalised_capability_name(name: str) -> str:
    """``name`` in its plain form: NFKC (fullwidth and other compatibility forms folded), format characters such as zero-width ones
    dropped, surrounding whitespace stripped, case folded."""
    import unicodedata  # noqa: PLC0415
    text = unicodedata.normalize("NFKC", name)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return unicodedata.normalize("NFKC", text.strip().casefold())


def _is_money_capability(capability: Any) -> bool:
    """Does ``capability`` (a name or a capability object) move money? A name is compared in its plain form, and a name that is not
    already in its plain form (other case, surrounding whitespace, zero-width or fullwidth characters, anything outside ASCII) counts as
    money whatever it says."""
    from .financial import FINANCIAL_CAPABILITIES, KERNEL_ONLY_CAPABILITIES  # noqa: PLC0415
    if not isinstance(capability, str) and (getattr(capability, "money", False) is True or getattr(capability, "moves_money", False) is True):
        return True
    name = capability if isinstance(capability, str) else getattr(capability, "name", "")
    if not isinstance(name, str):
        return False
    name = str.__getitem__(name, slice(None))           # an exact str copy: a str subclass's own methods take no part below
    plain = _normalised_capability_name(name)
    if plain != name or not plain.isascii():
        return True
    return plain.startswith(MONEY_CAPABILITY_PREFIXES) or plain in FINANCIAL_CAPABILITIES or plain in KERNEL_ONLY_CAPABILITIES


def _is_hardened_refund_adapter(adapter: Any) -> bool:
    """Is ``adapter`` really the hardened Stripe refund adapter, not one that names itself ``stripe`` or declares the right capabilities?
    It must be EXACTLY the connectors ``StripeAdapter`` class (by identity, no subclass) from the hardened release (its pin store module
    importable), offer the hardened execute (a write) and the read-only ``billing.refund.probe``, and hold NO pin store (it then refuses
    every refund itself, ``pin_store_required``). An adapter armed with any pin store is wrapped: a refund through the registry would
    otherwise reach Stripe with no ledger, approval or plan. The kernel still uses an armed adapter inside the wrapper
    (:func:`.financial._refund_adapter_for`)."""
    from .financial import REFUND_CAPABILITY, REFUND_PROBE_CAPABILITY  # noqa: PLC0415
    try:
        from redevops_connectors.providers import StripeAdapter  # noqa: PLC0415
        from redevops_connectors.providers import stripe_refund_pins  # noqa: F401, PLC0415 - present only in the hardened release
    except ImportError:                     # the locked older release: no hardened Stripe adapter exists
        return False
    if type(adapter) is not StripeAdapter:
        return False
    try:
        caps = {getattr(c, "name", ""): c for c in (adapter.capabilities() or ())}
    except Exception:  # noqa: BLE001
        return False
    ex, pr = caps.get(REFUND_CAPABILITY), caps.get(REFUND_PROBE_CAPABILITY)
    if ex is None or getattr(ex, "write", False) is not True or pr is None or getattr(pr, "write", True) is not False:
        return False
    return getattr(adapter, "_pins", None) is None and getattr(adapter, "pin_store", None) is None


def _needs_refund_wrapper(adapter: Any) -> bool:
    from .financial import HARDENED_REFUND_PROVIDERS, UNHARDENED_REFUND_PROVIDERS  # noqa: PLC0415
    provider = getattr(adapter, "provider", "")
    if provider in UNHARDENED_REFUND_PROVIDERS:
        return True
    try:
        money = any(_is_money_capability(c) for c in adapter.capabilities())
    except Exception:  # noqa: BLE001 - capabilities that cannot be read are treated as money-moving (default-deny)
        return True
    if not money:
        return False
    return not (provider in HARDENED_REFUND_PROVIDERS and _is_hardened_refund_adapter(adapter))


class RefundRefusingAdapter:
    """An adapter whose money-moving capabilities are refused at the port: ``execute`` of any money capability returns a
    NOT_APPLIED ``provider_not_hardened`` result and nothing reaches the provider; those capabilities are not advertised. Only an exact
    ``str`` equal to one of the wrapped adapter's advertised non-money capability names (fixed when it is wrapped) is forwarded; anything
    else (another spelling, a ``str`` subclass, an unadvertised name) is refused ``capability_not_offered``. The wrapped
    adapter's private members (``_do_execute`` and the like) are not reachable through the wrapper; everything else is the wrapped
    adapter's."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.provider = inner.provider
        self._allowed = self._allow_list(inner)       # worked out once, at wrap time

    @classmethod
    def _allow_list(cls, inner: Any) -> frozenset:
        """The exact names of the wrapped adapter's advertised capabilities that do not move money. Nothing else is ever forwarded; an
        adapter whose capabilities cannot be read forwards nothing."""
        try:
            caps = tuple(inner.capabilities())
        except Exception:  # noqa: BLE001
            return frozenset()
        names = set()
        for c in caps:
            name = getattr(c, "name", None)
            if type(name) is str and not cls._money(c):
                names.add(name)
        return frozenset(names)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):                        # never hand out the wrapped adapter's internals (e.g. _do_execute)
            raise AttributeError(f"{type(self).__name__} does not expose {name!r}")
        return getattr(self._inner, name)

    @staticmethod
    def _money(capability: str) -> bool:
        return _is_money_capability(capability)

    def capabilities(self) -> Tuple[Any, ...]:
        caps = getattr(self._inner, "capabilities", None)
        return tuple(c for c in (caps() if callable(caps) else ())
                     if type(getattr(c, "name", None)) is str and c.name in self._allowed and not self._money(c))

    def execute(self, capability: str, request: Mapping[str, Any], envelope: Any) -> Any:
        if type(capability) is str and capability in self._allowed:          # exact str, advertised, not money: the only thing forwarded
            return self._inner.execute(capability, request, envelope)
        from .financial import UNHARDENED_REFUND_PROVIDERS  # noqa: PLC0415
        name = capability if type(capability) is str else ""
        if name and self._money(name):
            why = UNHARDENED_REFUND_PROVIDERS.get(self.provider, "this provider's refund path is not hardened")
            return _RefusedResult(False, name, {"outcome": "not_applied", "reason": "provider_not_hardened"},
                                  error=f"refused: provider_not_hardened: {why}")
        return _RefusedResult(False, name, {"outcome": "not_applied", "reason": "capability_not_offered"},
                              error="refused: capability_not_offered: only the adapter's advertised capabilities that move no money are "
                                    "forwarded, by their exact name")


@dataclass(frozen=True)
class GovernedEnvelope:
    """The minimal governed authority a write executes under — content-addressed. Its
    presence is what a write adapter requires; the full membrane binding is upstream."""

    intent_hash: str
    capability: str
    provider: str
    tier: int

    def canonical_form(self) -> Dict[str, object]:
        return {"intent_hash": self.intent_hash, "capability": self.capability,
                "provider": self.provider, "tier": int(self.tier)}

    @property
    def binding(self) -> str:
        return content_hash(self.canonical_form())


@dataclass(frozen=True)
class ConnectReceipt:
    provider: str
    connected: bool
    already_connected: bool
    tier: int
    detail: str = ""


@dataclass(frozen=True)
class StepRun:
    capability: str
    provider: str
    tier: int
    ok: bool
    provider_object_id: str = ""
    reconciled: Optional[bool] = None  # None ⇒ not observable
    error: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)  # the provider payload (evidence to normalize)
    write: bool = False                 # a governed write (ran under an envelope) vs a read
    outcome: str = ""                   # the provider's data["outcome"] when it reports one (kept; never collapsed into ok/not ok)
    verification: Any = None            # a VerificationState decided by the step's own path (the financial path), else None
    receipt: Any = None                 # the FinancialReceipt of a money-moving step

    @property
    def terminal(self) -> bool:
        """False while the outcome is pending or unknown: such a step is never run again by a caller; it is observed or reconciled."""
        return self.outcome not in ("pending", "unknown")


@dataclass(frozen=True)
class MissionRun:
    intent_hash: str
    steps: Tuple[StepRun, ...]

    @property
    def ok(self) -> bool:
        return bool(self.steps) and all(s.ok for s in self.steps)

    @property
    def awaiting_reconciliation(self) -> Tuple[StepRun, ...]:
        """Steps whose outcome is pending or unknown: held, not failed, and never to be re-run by a caller."""
        return tuple(s for s in self.steps if not s.terminal)

    @property
    def reconciled(self) -> bool:
        observed = [s for s in self.steps if s.reconciled is not None]
        return bool(observed) and all(s.reconciled for s in observed)


class PlanNotConnectable(ValueError):
    """A plan with refusals or unresolved capabilities cannot be run."""


def connect_providers(
    plan: ConnectPlan, registry: AdapterRegistry, *,
    credential_refs: Optional[Mapping[str, str]] = None,
) -> Tuple[ConnectReceipt, ...]:
    """Drive ``adapter.connect`` for each ConnectStep (the one-click OAuth landing). An
    already-connected provider is a no-op; a provider with no registered adapter is
    reported unconnected rather than raising."""
    refs = dict(credential_refs or {})
    receipts = []
    for step in plan.connect_steps:
        adapter = registry.get(step.provider)
        if step.already_connected:
            receipts.append(ConnectReceipt(step.provider, True, True, step.tier, "already connected"))
            continue
        if adapter is None:
            receipts.append(ConnectReceipt(step.provider, False, False, step.tier, "no adapter registered"))
            continue
        state = adapter.connect({}, refs.get(step.provider, ""))
        receipts.append(ConnectReceipt(
            step.provider, bool(getattr(state, "connected", False)), False,
            step.tier, str(getattr(state, "detail", ""))))
    return tuple(receipts)


def _is_write(adapter: AdapterPort, capability: str) -> bool:
    for c in adapter.capabilities():
        if getattr(c, "name", "") == capability:
            return bool(getattr(c, "write", False))
    return False


def run_test_mission(
    plan: ConnectPlan, registry: AdapterRegistry, *,
    requests: Optional[Mapping[str, Mapping[str, Any]]] = None,
    mission_id: Optional[str] = None,
    financial: Optional[Callable[[Any], Any]] = None,
    approvals: Optional[Any] = None,
) -> MissionRun:
    """Run the plan's ordered test Mission through the adapters. Each write step executes
    under a :class:`GovernedEnvelope`; a step with a provider object id is reconciled by
    re-observing it (the 'no action is complete until observed' invariant), including a step
    whose outcome is ``pending`` (the object exists). Refuses a non-connectable plan.

    A money-moving step (``billing.refund.execute``) never reaches the adapter directly: it runs
    through :mod:`.financial`, which builds the request with the KERNEL's identity (``mission_id``:
    the caller's mission / run id, REQUIRED for a money step: without it the step is refused
    ``mission_id_required`` with no call, never given a made-up or per-plan id that approvals could not
    match or two runs would share; ``action_id`` = ``step-<n>-<capability>``; ``plan_digest`` = the
    plan's intent hash), refuses missing fields, and keeps pending / unknown outcomes held.
    ``financial(adapter)`` builds that path (default :func:`.financial.financial_actions_for`: the
    deployment's shared ledger, with ``approvals`` as its approval verifier; none = refunds refused).
    A kernel-only capability (``billing.refund.probe``) is never run as a plan step."""
    if not plan.connectable:
        raise PlanNotConnectable("plan has refusals or unresolved capabilities")
    from .financial import FINANCIAL_CAPABILITIES, KERNEL_ONLY_CAPABILITIES, financial_actions_for  # noqa: PLC0415
    reqs = dict(requests or {})
    tier_by = {(cap, s.provider): s.tier for s in plan.connect_steps for cap in s.capabilities}
    mid = mission_id or ""                       # no default: a money step without the caller's mission id is refused
    build = financial or (lambda a: financial_actions_for(a, approvals=approvals))

    steps = []
    for index, ms in enumerate(plan.test_mission):
        adapter = registry.get(ms.provider)
        tier = tier_by.get((ms.capability, ms.provider), 0)
        if adapter is None:
            steps.append(StepRun(ms.capability, ms.provider, tier, False, error="no adapter registered"))
            continue
        if ms.capability in KERNEL_ONLY_CAPABILITIES:
            steps.append(StepRun(ms.capability, ms.provider, tier, False,
                                 error="refused: kernel_only_capability: run only inside the kernel's financial path",
                                 data={"outcome": "not_applied", "reason": "kernel_only_capability"}, outcome="not_applied"))
            continue
        envelope = (GovernedEnvelope(plan.intent_hash, ms.capability, ms.provider, tier)
                    if _is_write(adapter, ms.capability) else None)
        if ms.capability in FINANCIAL_CAPABILITIES:
            steps.append(_financial_step(
                ms, adapter, tier, reqs.get(ms.capability, {}),
                envelope or GovernedEnvelope(plan.intent_hash, ms.capability, ms.provider, tier),
                mission_id=mid, action_id=f"step-{index}-{ms.capability}", plan_digest=plan.intent_hash, financial=build))
            continue
        result = adapter.execute(ms.capability, reqs.get(ms.capability, {}), envelope)
        ok = bool(getattr(result, "ok", False))
        oid = str(getattr(result, "provider_object_id", ""))
        err = str(getattr(result, "error", ""))
        data = dict(getattr(result, "data", {}) or {})   # provider payload → evidence to normalize
        data.pop("probe_token", None)                    # a probe token never leaves the kernel's financial path
        outcome = data.get("outcome") if isinstance(data.get("outcome"), str) else ""
        reconciled: Optional[bool] = None
        if oid and (ok or outcome == "pending"):
            try:
                obs = adapter.observe(oid)
                reconciled = bool(getattr(obs, "found", False))
            except Exception:  # noqa: BLE001 — an adapter that can't observe leaves it UNKNOWN
                reconciled = None
        steps.append(StepRun(ms.capability, ms.provider, tier, ok, oid, reconciled, err, data,
                             envelope is not None, outcome=outcome))
    return MissionRun(plan.intent_hash, tuple(steps))


def _financial_step(ms: Any, adapter: Any, tier: int, inputs: Mapping[str, Any], envelope: GovernedEnvelope, *,
                    mission_id: str, action_id: str, plan_digest: str, financial: Optional[Callable[[Any], Any]]) -> StepRun:
    """One money-moving step through the kernel's financial path. A refused request is NOT_APPLIED with no adapter call; a failure of the
    financial path itself is UNKNOWN (held), never a failure: the refund may have been sent."""
    from .business.receipts import VerificationState  # noqa: PLC0415
    from .financial import FinancialActionRefused, FinancialOutcome, RefundRequest, financial_actions_for  # noqa: PLC0415
    try:
        req = RefundRequest.from_inputs(inputs, mission_id=mission_id, action_id=action_id, provider=ms.provider,
                                        plan_digest=plan_digest)
    except FinancialActionRefused as e:
        return StepRun(ms.capability, ms.provider, tier, False, error=f"refused: {e.reason}: {e.detail}",
                       data={"outcome": "not_applied", "reason": e.reason, "retryable": False}, write=True,
                       outcome="not_applied", verification=VerificationState.NOT_APPLICABLE)
    try:
        rc = (financial or financial_actions_for)(adapter).execute(req, envelope)
    except Exception as e:  # noqa: BLE001 - the outcome is not known
        return StepRun(ms.capability, ms.provider, tier, False, error=f"outcome_unknown: the financial path raised {type(e).__name__}",
                       data={"outcome": "unknown", "reason": "financial_path_raised", "retryable": False}, write=True,
                       outcome="unknown", verification=VerificationState.UNKNOWN)
    reconciled = {VerificationState.VERIFIED: True, VerificationState.REFUTED: False}.get(rc.verification)
    data: Dict[str, Any] = {"outcome": rc.outcome.value, "reason": rc.reason, "outcome_reason": rc.reason, "retryable": False,
                            "receipt": rc.to_dict()}
    if rc.provider_object_id:                 # a refund exists (any outcome): its facts are evidence, in the provider's own shape
        data.update({"object": "refund", "id": rc.provider_object_id, "charge": rc.charge, "amount": rc.amount,
                     "currency": rc.currency, "status": rc.refund_status, "reason": req.reason})
    return StepRun(ms.capability, ms.provider, tier, rc.outcome is FinancialOutcome.APPLIED, rc.provider_object_id, reconciled,
                   rc.error, data, True, outcome=rc.outcome.value, verification=rc.verification, receipt=rc)


@dataclass(frozen=True)
class Explanation:
    """The EXPLAIN surface: per-step capability, provider, tier, provenance (where the
    provider choice came from), status and reconciliation — plus any refusals. This is the
    operator view; the small-business UI renders it in business language."""

    intent_hash: str
    connectable: bool
    steps: Tuple[Dict[str, Any], ...]
    refusals: Tuple[Dict[str, Any], ...]

    def to_text(self) -> str:
        lines = [f"plan {self.intent_hash[:16]}… — {'connectable' if self.connectable else 'NOT connectable'}"]
        for s in self.steps:
            recon = "" if s["reconciled"] is None else (" · reconciled" if s["reconciled"] else " · UNRECONCILED")
            lines.append(f"  {s['capability']} → {s['provider']} (tier {s['tier']}, {s['provenance']}) "
                         f"[{s['status']}]{recon}")
        for r in self.refusals:
            lines.append(f"  refused: {r['capability']} — {r['detail']}")
        return "\n".join(lines)


def explain(plan: ConnectPlan, run: Optional[MissionRun] = None) -> Explanation:
    """Explain a plan (and, if given, its run). Provenance is the resolution source
    (named/connected/preferred/default) — the 'who chose this provider' axis governance
    reads."""
    source_by = {r.capability: r.source for r in plan.resolutions}
    run_by = {(s.capability, s.provider): s for s in run.steps} if run else {}
    steps = []
    for ms in plan.test_mission:
        sr = run_by.get((ms.capability, ms.provider))
        if sr is None:
            status = "planned"
        elif not sr.terminal:
            status = f"held: {sr.outcome}"     # pending / unknown: not failed, never re-run; observed or reconciled
        else:
            status = "ok" if sr.ok else "failed"
        steps.append({
            "capability": ms.capability, "provider": ms.provider,
            "tier": next((s.tier for s in plan.connect_steps
                          if ms.provider == s.provider and ms.capability in s.capabilities), 0),
            "provenance": source_by.get(ms.capability, ""),
            "status": status,
            "reconciled": (sr.reconciled if sr else None),
        })
    refusals = [{"capability": r.dimension, "detail": r.detail} for r in plan.refusals]
    return Explanation(plan.intent_hash, plan.connectable, tuple(steps), tuple(refusals))
