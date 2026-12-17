"""A connector-free double with the SHAPE of the hardened Stripe refund adapter (redevops-connectors #32): it advertises
``billing.refund.execute`` (write) and ``billing.refund.probe`` (read), answers a refund with ``data.outcome`` and a ``re_`` id, and
reads the refund back by id through ``observe``. For tests of callers of the financial path (execution, acceptance, business runner) that
must not depend on the connectors release; the real adapter is exercised in tests/test_financial_actions_stripe.py."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

from agentic_os.integrations.financial import FinancialActionLedger, FinancialActions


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


class HardenedRefundDouble:
    """``outcome`` scripts the refund answer: applied (default), pending, unknown, not_applied, failed. Non-refund capabilities in
    ``extra`` answer ok with ``<provider>:<capability>:1``."""

    def __init__(self, provider: str = "stripe", *, outcome: str = "applied", extra: Tuple[Cap, ...] = ()):
        self.provider, self.outcome, self.extra = provider, outcome, tuple(extra)
        self.refunds: Dict[str, Dict[str, Any]] = {}
        self.calls: list = []

    def capabilities(self) -> Tuple[Cap, ...]:
        return (Cap("billing.refund.execute", 4, True), Cap("billing.refund.probe", 1, False)) + self.extra

    def connect(self, config: Mapping[str, Any], credential_ref: str) -> Any:
        return type("State", (), {"connected": True, "detail": f"{self.provider} connected"})()

    def execute(self, capability: str, request: Mapping[str, Any], envelope: Optional[object]) -> Result:
        self.calls.append((capability, dict(request), envelope is not None))
        if capability == "billing.refund.probe":
            return Result(False, data={"verdict": "inconclusive"})
        if capability != "billing.refund.execute":
            if any(c.name == capability for c in self.extra):
                return Result(True, f"{self.provider}:{capability}:1")
            return Result(False, error="unsupported")
        if envelope is None:
            return Result(False, error="execution envelope required", data={"outcome": "not_applied"})
        if self.outcome in ("not_applied", "unknown"):
            return Result(False, error=f"outcome_{self.outcome}", data={"outcome": self.outcome})
        rid = "re_" + hashlib.sha256(str(request.get("idempotency_key")).encode()).hexdigest()[:16]
        status = {"applied": "succeeded", "pending": "pending", "failed": "failed"}[self.outcome]
        self.refunds[rid] = {"id": rid, "object": "refund", "status": status, "amount": request.get("amount"),
                             "currency": request.get("currency"), "charge": request.get("charge"),
                             "metadata": {"agentic_idempotency_key": request.get("idempotency_key")}}
        return Result(self.outcome == "applied", rid, "" if self.outcome == "applied" else f"refund {status}",
                      data={"outcome": self.outcome, **self.refunds[rid]})

    def observe(self, ref: str) -> Obs:
        if ref in self.refunds:
            return Obs(True, self.refunds[ref])
        return Obs(ref.startswith(f"{self.provider}:"))


def ledger_financial(tmp_path) -> Any:
    """``financial=`` for run_test_mission / run_acceptance: the financial path over a ledger in ``tmp_path``."""
    led = FinancialActionLedger(str(tmp_path / "refund_pins.sqlite3"))
    return lambda adapter: FinancialActions(adapter, ledger=led)


PLAN_DIGEST = "sha256:" + "b" * 64
REFUND_INPUTS = {"charge": "ch_TEST123", "amount": 400, "currency": "usd", "plan_digest": PLAN_DIGEST,
                 "approval_ref": "approval-0001"}
