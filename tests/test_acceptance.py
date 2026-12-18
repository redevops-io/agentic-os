"""The cross-system acceptance harness — the P0 gate. Driven with fake adapters/sources
(no live provider), it proves the whole composition: actions + evidence + a governed
approval gate + verification + a Projects projection, and that a missing provider ABSTAINS
rather than fails. The money leg is exercised in all three gate states, through the kernel's financial path against
a double with the hardened Stripe adapter's shape; Polar refunds are refused."""
from __future__ import annotations

import pytest

from agentic_os.integrations.acceptance import LegStatus, run_acceptance
from tests._fake_hardened_refund import ENV, REFUND_INPUTS, Cap, HardenedRefundDouble, ledger_financial


class FakeResult:
    def __init__(self, ok=True, oid="obj_1", error=""):
        self.ok = ok
        self.provider_object_id = oid
        self.error = error


class FakeObs:
    def __init__(self, found=True):
        self.found = found


class FakeAdapter:
    """An AdapterPort double: records writes and requires an envelope for them."""
    def __init__(self, provider, ok=True):
        self.provider = provider
        self.ok = ok
        self.calls = []

    def execute(self, capability, request, envelope):
        self.calls.append((capability, dict(request), envelope is not None))
        return FakeResult(ok=self.ok, oid=f"{self.provider}:{capability}")

    def observe(self, ref):
        return FakeObs(found=True)


class FakeEvidence:
    def __init__(self, provider, refs, record_count=None, observed_at=""):
        self.provider = provider
        self.refs = refs
        self.record_count = record_count
        self.observed_at = observed_at


def _all_actions(refund_outcome="applied"):
    actions = {p: FakeAdapter(p) for p in ("whatsapp_business", "hubspot", "slack")}
    actions["stripe"] = HardenedRefundDouble("stripe", outcome=refund_outcome, extra=(Cap("billing.charge.find", 1, False),))
    return actions


#: the refund's explicit business inputs (amount, currency, original charge, plan digest, approval record reference)
REQUESTS = {"billing.refund.execute": dict(REFUND_INPUTS)}
MID = "mission-acceptance-1"


def _fin(tmp_path):
    return ledger_financial(tmp_path, approve_for=MID)


def _all_evidence():
    return {
        "db": FakeEvidence("postgres", [{"ref": "postgres:customers#0", "summary": "id=8821"}],
                           record_count=3, observed_at="2026-09-09T11:31:00Z"),
        "policy": FakeEvidence("google_drive", [{"ref": "gdrive:f1", "summary": "Refund Policy.pdf"}]),
    }




def test_gate_halts_without_approval_and_no_money_moves(tmp_path):
    actions = _all_actions()
    rep = run_acceptance(actions=actions, evidence=_all_evidence(), approved=None, envelope=ENV, requests=REQUESTS,
                         mission_id=MID, financial=_fin(tmp_path))
    refund = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    assert refund.status is LegStatus.AWAITING_APPROVAL   # halted at the human gate
    assert rep.gate_enforced and rep.passed                # composition holds; nothing refused
    # evidence was actually gathered (query + file)
    assert any(l.status is LegStatus.RETRIEVED and "records retrieved" in l.detail for l in rep.legs)
    assert not any(c[0] == "billing.refund.execute" for c in actions["stripe"].calls)


def test_approved_but_safe_mode_withholds_the_refund(tmp_path):
    rep = run_acceptance(actions=_all_actions(), evidence=_all_evidence(), approved=True, envelope=ENV,
                         execute_writes=False, requests=REQUESTS, mission_id=MID, financial=_fin(tmp_path))
    refund = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    assert refund.status is LegStatus.WITHHELD             # approved, but money withheld by default
    assert rep.passed and rep.gate_enforced


def test_approved_sandbox_executes_and_verifies_under_an_envelope(tmp_path):
    actions = _all_actions()
    rep = run_acceptance(actions=actions, evidence=_all_evidence(), approved=True, envelope=ENV,
                         execute_writes=True, requests=REQUESTS, mission_id=MID, financial=_fin(tmp_path))
    refund = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    verify = next(l for l in rep.legs if l.name == "Verify refund")
    assert refund.status is LegStatus.EXECUTED and verify.status is LegStatus.VERIFIED
    assert rep.passed
    # the refund write went through WITH the governed envelope
    writes = [c for c in actions["stripe"].calls if c[0] == "billing.refund.execute"]
    assert len(writes) == 1 and writes[0][2] is True       # envelope present on the write
    # the key is the kernel's, derived from the caller's mission id
    assert writes[0][1]["idempotency_key"].startswith("refund-") and refund.object_id.startswith("re_")


def test_a_refund_without_explicit_fields_is_refused_and_fails_the_gate(tmp_path):
    actions = _all_actions()
    rep = run_acceptance(actions=actions, evidence=_all_evidence(), approved=True, envelope=ENV, execute_writes=True,
                         requests={"billing.refund.execute": {"charge": "ch_TEST123"}}, mission_id=MID, financial=_fin(tmp_path))
    refund = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    assert refund.status is LegStatus.REFUSED and "amount_required" in refund.detail and not rep.passed
    assert not any(c[0] == "billing.refund.execute" for c in actions["stripe"].calls)


@pytest.mark.parametrize("outcome", ["pending", "drop_after"])
def test_a_pending_or_unknown_refund_is_held_and_the_gate_does_not_pass(tmp_path, outcome):
    actions = _all_actions(refund_outcome=outcome)
    rep = run_acceptance(actions=actions, evidence=_all_evidence(), approved=True, envelope=ENV, execute_writes=True,
                         requests=REQUESTS, mission_id=MID, financial=_fin(tmp_path))
    refund = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    assert refund.status is LegStatus.HELD and "do not refund again" in refund.detail
    assert rep.held and not rep.passed and rep.gate_enforced
    assert not any(l.name == "Verify refund" for l in rep.legs)
    assert rep.to_projection()["verdict"]["held"]


def test_a_polar_refund_is_refused_until_its_hardening_lands(tmp_path):
    actions = _all_actions()
    actions["polar"] = FakeAdapter("polar")
    rep = run_acceptance(actions=actions, evidence=_all_evidence(), approved=True, envelope=ENV, execute_writes=True,
                         requests=REQUESTS, refund_provider="polar", mission_id=MID, financial=_fin(tmp_path))
    refund = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    assert refund.status is LegStatus.REFUSED and "provider_not_hardened" in refund.detail and not rep.passed
    assert not any(c[0] == "billing.refund.execute" for c in actions["polar"].calls)


def test_rejection_moves_no_money_and_is_not_a_failure(tmp_path):
    rep = run_acceptance(actions=_all_actions(), evidence=_all_evidence(), approved=False, envelope=ENV,
                         execute_writes=True, requests=REQUESTS, mission_id=MID, financial=_fin(tmp_path))
    refund = next(l for l in rep.legs if l.capability == "billing.refund.execute")
    assert refund.status is LegStatus.REJECTED and rep.passed  # a clean "no", not REFUSED


def test_missing_providers_abstain_and_the_mission_still_runs_its_connected_legs():
    # Only Slack (action) + the DB (evidence) are connected — the live state today.
    rep = run_acceptance(actions={"slack": FakeAdapter("slack")},
                         evidence={"db": _all_evidence()["db"]}, approved=None, envelope=ENV)
    status = {l.name: l.status for l in rep.legs}
    assert status["Intake WhatsApp message"] is LegStatus.ABSTAINED   # WhatsApp not connected
    assert status["Refund policy (Drive)"] is LegStatus.ABSTAINED     # Drive not connected
    assert status["Request approval"] is LegStatus.EXECUTED           # Slack ran
    assert any(l.status is LegStatus.RETRIEVED for l in rep.legs)     # Postgres evidence retrieved
    assert rep.passed                                                 # abstain is not failure


def test_projection_shape_for_projects(tmp_path):
    rep = run_acceptance(actions=_all_actions(), evidence=_all_evidence(), approved=True, envelope=ENV,
                         execute_writes=True, requests=REQUESTS, mission_id=MID, financial=_fin(tmp_path))
    proj = rep.to_projection()
    assert proj["verdict"]["passed"] is True
    assert proj["verdict"]["evidence_count"] >= 3          # the 3 retrieved DB records
    assert any(s["capability"] == "billing.refund.execute" for s in proj["steps"])
    assert proj["context_used"]  # evidence legs surface as context used


def test_a_live_adapter_failure_is_refused_and_fails_the_gate():
    actions = _all_actions()
    actions["slack"] = FakeAdapter("slack", ok=False)     # approval request fails
    rep = run_acceptance(actions=actions, evidence=_all_evidence(), approved=None, envelope=ENV)
    assert any(l.status is LegStatus.REFUSED for l in rep.legs)
    assert rep.passed is False                             # a real failure fails the P0 gate
