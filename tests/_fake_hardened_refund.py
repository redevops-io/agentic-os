"""Connector-free doubles for the kernel's financial path, so its guards run in CI under any connectors pin.

``HardenedRefundDouble`` has the SHAPE and the refund semantics the kernel relies on of the hardened Stripe adapter (redevops-connectors
#32): ``billing.refund.execute`` (write) and ``billing.refund.probe`` (read); ``data.outcome`` on every answer; a write-ahead record per key
in its pin store (a ``retired`` record, or any record it did not write, blocks every send); a probe that lists refunds by key and returns
a single-use token when none is found; a re-send of a key on record only with that token; the refund read back by id through ``observe``.
Scripted faults: ``drop_before`` (nothing reaches the provider, answer lost), ``drop_after`` (applied, answer lost), ``pending``,
``failed``, ``reject`` (definite rejection), ``transient`` (a read failed before the send), ``key_reuse``; ``hidden`` models list lag.
The REAL adapter runs the same scenarios in tests/test_financial_actions_stripe.py.

``kernel(...)`` wires a :class:`FinancialActions` the way a deployment does: an initialised refund state file, the double's store as the
deployment's shared store, an approval verifier over approval records, and a reconciliation authority with the supervisor's capability and
a person-verifier for operators."""
from __future__ import annotations

import hashlib
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from agentic_os.integrations import financial as F
from agentic_os.integrations.execution import GovernedEnvelope
from agentic_os.mission.principal import PrincipalIssuer
from agentic_os.overlays import Principal

ENV = GovernedEnvelope("sha256:" + "0" * 64, "billing.refund.execute", "stripe", 4)
PLAN = "sha256:" + "b" * 64


@dataclass(frozen=True)
class Cap:
    name: str
    tier: int = 0
    write: bool = False


@dataclass(frozen=True)
class Result:
    ok: bool
    provider_object_id: str = ""
    error: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Obs:
    found: bool
    data: Mapping[str, Any] = field(default_factory=dict)


class MemoryPinStore:
    """The atomic primitives the kernel uses on the deployment's pin store."""

    def __init__(self) -> None:
        self.d: Dict[str, dict] = {}
        self.lock = threading.Lock()

    def get(self, key: str) -> Optional[dict]:
        with self.lock:
            r = self.d.get(key)
            return dict(r) if r is not None else None

    def put(self, key: str, rec: dict) -> None:
        with self.lock:
            self.d[key] = dict(rec)

    def put_if_absent(self, key: str, rec: dict) -> bool:
        with self.lock:
            if key in self.d:
                return False
            self.d[key] = dict(rec)
            return True

    def replace_if(self, key: str, expected: dict, rec: dict) -> bool:
        with self.lock:
            if self.d.get(key) != expected:
                return False
            self.d[key] = dict(rec)
            return True


class HardenedRefundDouble:
    def __init__(self, provider: str = "stripe", *, outcome: str = "applied", extra: Tuple[Cap, ...] = (), store: Any = None):
        self.provider, self.extra = provider, tuple(extra)
        self.default = outcome                     # applied | pending | failed | reject | transient | drop_before | drop_after | key_reuse
        self.script: List[str] = []                # per refund POST, consumed first
        self._pins = store if store is not None else MemoryPinStore()
        self.refunds: Dict[str, Dict[str, Any]] = {}    # by refund id
        self.hidden: set = set()                   # refund ids the list does not show yet
        self.tokens: Dict[str, str] = {}
        self.calls: list = []
        self.posts: list = []
        self.on_post = None                        # hook(request) called when a POST "is on the wire"
        self.lock = threading.RLock()

    def capabilities(self) -> Tuple[Cap, ...]:
        return (Cap("billing.refund.execute", 4, True), Cap("billing.refund.probe", 1, False)) + self.extra

    def connect(self, config: Mapping[str, Any], credential_ref: str) -> Any:
        return type("State", (), {"connected": True, "detail": f"{self.provider} connected"})()

    # -- helpers --
    def _by_key(self, key: str, *, listed: bool) -> List[Dict[str, Any]]:
        return [r for r in self.refunds.values() if r["metadata"]["agentic_idempotency_key"] == key and not (listed and r["id"] in self.hidden)]

    @staticmethod
    def _answer(r: Dict[str, Any]) -> Result:
        st = r["status"]
        out = {"succeeded": "applied", "pending": "pending", "failed": "failed"}[st]
        return Result(out == "applied", r["id"], "" if out == "applied" else f"refund {st}",
                      data={"outcome": out, "reason": "refund_for_key", "refund_status": st, **{k: r[k] for k in ("amount", "currency", "charge")}})

    def _create(self, request: Mapping[str, Any], status: str) -> Dict[str, Any]:
        key = request["idempotency_key"]
        existing = self._by_key(key, listed=False)
        if existing:                                # the provider's same-key replay
            return existing[0]
        rid = "re_" + hashlib.sha256(f"{key}:{len(self.refunds)}".encode()).hexdigest()[:16]
        r = {"id": rid, "object": "refund", "status": status, "amount": request.get("amount", 1099), "currency": request.get("currency"),
             "charge": request.get("charge"), "metadata": {"agentic_idempotency_key": key}}
        self.refunds[rid] = r
        return r

    # -- the port --
    def execute(self, capability: str, request: Mapping[str, Any], envelope: Optional[object]) -> Result:
        self.calls.append((capability, dict(request), envelope is not None))
        if capability == "billing.refund.probe":
            return self._probe(request)
        if capability != "billing.refund.execute":
            if any(c.name == capability for c in self.extra):
                return Result(True, f"{self.provider}:{capability}:1")
            return Result(False, error="unsupported")
        if envelope is None:
            return Result(False, error="envelope required", data={"outcome": "not_applied", "reason": "envelope_required"})
        key = request["idempotency_key"]
        with self.lock:
            rec = self._pins.get(key)
            if rec is not None and rec.get("state") not in (None, "completed"):
                return Result(False, error="outcome_unknown: pin_store_unreadable", data={"outcome": "unknown", "reason": "pin_store_unreadable"})
            if rec is not None and rec.get("state") == "completed":
                return self._answer(self.refunds[rec["refund_id"]])
            if rec is not None:                     # an unresolved attempt: only with this instance's probe token
                if self.tokens.pop(key, None) != request.get("probe_token") or not request.get("probe_token"):
                    return Result(False, error="outcome_unknown: probe_required", data={"outcome": "unknown", "reason": "probe_required"})
            mode = self.script.pop(0) if self.script else self.default
            if mode == "reject":
                return Result(False, error="rejected", data={"outcome": "not_applied", "reason": "rejected_by_provider"})
            if mode == "transient":
                return Result(False, error="charge_unreadable", data={"outcome": "not_applied", "reason": "charge_unreadable"})
            if mode == "key_reuse":
                rid = "re_EXISTING0001"
                return Result(False, rid, "idempotency_key_reuse", data={"outcome": "not_applied", "reason": "idempotency_key_reuse",
                                                                         "existing_refund_id": rid})
            self._pins.put(key, {"sent_at": 1.0, "attempt": 1})
            self.tokens.pop(key, None)
        self.posts.append(dict(request))
        if self.on_post:
            self.on_post(request)
        with self.lock:
            if mode == "drop_before":
                return Result(False, error="outcome_unknown: no_answer", data={"outcome": "unknown", "reason": "no_answer"})
            r = self._create(request, {"pending": "pending", "failed": "failed"}.get(mode, "succeeded"))
            self._pins.put(key, {"state": "completed", "refund_id": r["id"]})
            if mode == "drop_after":
                return Result(False, error="outcome_unknown: no_answer", data={"outcome": "unknown", "reason": "no_answer"})
            return self._answer(r)

    def _probe(self, request: Mapping[str, Any]) -> Result:
        key = request["idempotency_key"]
        with self.lock:
            hits = self._by_key(key, listed=True)
            if hits:
                a = self._answer(hits[0])
                return Result(a.ok, a.provider_object_id, a.error, data=dict(a.data, verdict="found"))
            tok = uuid.uuid4().hex
            self.tokens[key] = tok
            return Result(True, data={"outcome": "absent", "verdict": "absent", "probe_token": tok})

    def settle(self, status: str = "succeeded") -> None:
        for r in self.refunds.values():
            if r["status"] == "pending":
                r["status"] = status

    def observe(self, ref: str) -> Obs:
        if ref in self.refunds:
            return Obs(True, dict(self.refunds[ref]))
        return Obs(ref.startswith(f"{self.provider}:"))


# ── approvals, authority, wiring ───────────────────────────────────────────────────────────────────────────────────────────────────────
class Approvals:
    """Approval records (retail's sealed plan + approval stand behind the same port). Each decision is valid from ``issued_at`` (default:
    a minute ago, or ``issued_at=`` given here for tests on a fake clock) for ``valid_s`` (default 30 days)."""

    def __init__(self, *, issued_at: Optional[float] = None, valid_s: float = 30 * 24 * 3600.0) -> None:
        self.records: Dict[str, Dict[str, Any]] = {}
        self.issued_at, self.valid_s = issued_at, valid_s

    def approve(self, approval_ref: str, *, mission_id: str, plan_digest: str = PLAN, charge: str = "ch_TEST123", amount: Optional[int] = 400,
                full_refund: bool = False, currency: str = "usd", approver: str = "approver-jane", decision: str = "approved",
                action_id: str = "", issued_at: Optional[float] = None, expires_at: Optional[float] = None) -> str:
        issued = issued_at if issued_at is not None else (self.issued_at if self.issued_at is not None else time.time() - 60)
        self.records[approval_ref] = {"decision": decision, "approval_ref": approval_ref, "plan_digest": plan_digest, "mission_id": mission_id,
                                      "target": f"stripe:charge:{charge}", "currency": currency, "approver": approver,
                                      "amount": None if full_refund else amount, "full_refund": full_refund, "action_id": action_id,
                                      "issued_at": issued, "expires_at": expires_at if expires_at is not None else issued + self.valid_s}
        return approval_ref

    def for_request(self, req: F.RefundRequest, *, approver: str = "approver-jane") -> str:
        return self.approve(req.approval_ref, mission_id=req.mission_id, plan_digest=req.plan_digest, charge=req.target_id,
                            amount=req.amount, full_refund=req.full_refund, currency=req.currency, approver=approver)

    def verifier(self) -> F.RecordApprovalVerifier:
        return F.RecordApprovalVerifier(self.records.get)


ISSUER = PrincipalIssuer("test-sign-in")
SUPERVISOR = F.SupervisorCapability()


def operator(actor: str = "ops-alex", *, roles=("refund_operator",), method: str = "projects-sign-in", issuer: PrincipalIssuer = ISSUER):
    return issuer.issue(Principal(id=actor, kind="user", roles=tuple(roles)), method=method)


def authority() -> F.ReconciliationAuthority:
    return F.ReconciliationAuthority(supervisor=SUPERVISOR, principals=ISSUER)


def state_file(tmp_path, name: str = "refund_pins.sqlite3") -> str:
    return F.initialise_refund_state(path=str(tmp_path / "state" / name))


def bind(adapter: Any, path: str) -> F.FinancialActionLedger:
    """Make ``adapter``'s store the deployment's shared store for ``path`` (what live.py does with the connectors SqlitePinStore)."""
    led = F.shared_action_ledger(path=path)
    F._STORES[led.path] = F._refund_adapter_for(adapter)._pins       # through the registry's wrapper, as the kernel does
    return led


def kernel(adapter: Any, path: str, approvals: Optional[Approvals] = None, **kw: Any) -> F.FinancialActions:
    led = bind(adapter, path)
    kw.setdefault("retry_min_age_s", 0.0)
    kw.setdefault("operator_min_age_s", 0.0)
    return F.FinancialActions(adapter, ledger=led, approvals=(approvals or Approvals()).verifier() if approvals is not False else None,
                              authority=authority(), **kw)


def ledger_financial(tmp_path, approvals: Optional[Approvals] = None, *, approve_for: str = "", inputs: Optional[Mapping[str, Any]] = None,
                     plan_digest: str = "") -> Any:
    """``financial=`` for run_test_mission / run_acceptance: the financial path over a fresh state file in ``tmp_path``. With
    ``approve_for`` (a mission id), an approval record exists for ``inputs`` (default :data:`REFUND_INPUTS`) in that mission, under
    ``plan_digest`` (default the inputs' own)."""
    path = state_file(tmp_path)
    appr = approvals if approvals is not None else Approvals()
    if approve_for:
        i = dict(inputs or REFUND_INPUTS)
        appr.approve(i["approval_ref"], mission_id=approve_for, plan_digest=plan_digest or i.get("plan_digest", PLAN), charge=i["charge"],
                     amount=i.get("amount"), full_refund=bool(i.get("full_refund")), currency=i["currency"])
    return lambda adapter: kernel(adapter, path, appr)


REFUND_INPUTS = {"charge": "ch_TEST123", "amount": 400, "currency": "usd", "plan_digest": PLAN, "approval_ref": "approval-0001"}
