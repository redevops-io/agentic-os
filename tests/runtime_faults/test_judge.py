"""The oracle can fail: each invariant is shown to hold on a consistent synthetic record and to stop holding on a damaged one. And the committed
declaration is the catalogue's."""
from __future__ import annotations

import copy

from tests.runtime_faults import backends, catalogue, evidence, judge


def consistent():
    """One step, dispatched under one reservation, one effect, recorded."""
    cap, key, lease = "w0.commit", "m:1:committed", "m:n:a1"
    journal = [{"event": "received", "capability": cap, "key": key, "lease_id": lease, "applied": True, "ts": 10.0}]
    ledger = {lease: {"state": "settled", "meta": {"capability": cap, "idempotency_key": key}}}
    events = [{"type": t, "ts": ts, "payload": p} for t, ts, p in (
        ("NodeDispatched", 9.0, {"node_id": "n", "capability": cap}),
        ("NodeSucceeded", 11.0, {"node_id": "n", "capability": cap}),
        ("MissionStateChanged", 12.0, {"state": "succeeded"}))]
    return {"journal": journal, "ledger": ledger, "log": {"events": events, "chain_ok": True, "anchor": "ok", "torn_tail": False},
            "planned": (cap,), "invariants": catalogue.REVOCATION, "revoked_at": 100.0}


def failing(world):
    return sorted(k for k, v in judge.judge(**world).items() if not v["holds"])


def damaged(change):
    world = copy.deepcopy(consistent())
    change(world)
    return failing(world)


def test_a_consistent_record_holds_every_invariant():
    assert failing(consistent()) == []


def test_a_second_effect_under_the_same_reservation_is_seen():
    assert damaged(lambda w: w["journal"].append(dict(w["journal"][0], ts=10.5))) == [
        "effect_once_per_reservation", "effect_once_per_step", "unknown_never_resent"]


def test_a_resend_is_justified_only_by_a_recorded_not_executed_resolution():
    def resend(w):
        w["journal"][0]["applied"] = False
        w["journal"].append(dict(w["journal"][0], ts=10.5, applied=True, lease_id="m:n:a2"))
        w["ledger"] = {"m:n:a1": {"state": "released", "meta": w["ledger"]["m:n:a1"]["meta"]},
                       "m:n:a2": {"state": "settled", "meta": w["ledger"]["m:n:a1"]["meta"]}}

    def justified(w):
        resend(w)
        w["log"]["events"].insert(1, {"type": "ReconciliationResolved", "ts": 10.2, "payload": {"executed": False, "lease_id": "m:n:a1", "node_id": "n"}})

    assert damaged(resend) == ["unknown_never_resent"]
    assert damaged(justified) == []


def test_an_effect_without_a_reservation_or_with_one_that_was_never_dispatched_is_seen():
    assert damaged(lambda w: w["journal"][0].update(lease_id="")) == ["effect_has_reservation"]
    assert "effect_has_reservation" in damaged(lambda w: w["ledger"]["m:n:a1"].update(state="reserved"))


def test_disagreement_between_the_three_records_is_seen():
    assert "records_agree" in damaged(lambda w: w.update(journal=[]))                      # success recorded, no effect
    assert "records_agree" in damaged(lambda w: w["ledger"]["m:n:a1"].update(state="released"))
    assert "records_agree" in damaged(lambda w: w["ledger"]["m:n:a1"].update(state="dispatched"))
    assert "records_agree" in damaged(lambda w: w["log"]["events"].pop(1))                # succeeded mission, step missing


def test_a_broken_log_a_stuck_mission_and_an_effect_after_revocation_are_seen():
    assert damaged(lambda w: w["log"].update(chain_ok=False)) == ["log_integrity"]
    assert damaged(lambda w: w["log"].update(anchor="truncated")) == ["log_integrity"]
    assert "terminal_or_parked_with_reason" in damaged(lambda w: w["log"]["events"][-1]["payload"].update(state="running"))
    assert "terminal_or_parked_with_reason" in damaged(lambda w: w["log"]["events"][-1]["payload"].update(state="waiting_reconciliation"))
    assert damaged(lambda w: w.update(revoked_at=5.0)) == ["no_effect_after_revocation"]
    assert damaged(lambda w: w.update(revoked_at=None)) == ["no_effect_after_revocation"]


def test_the_committed_declaration_is_the_catalogue_with_exact_counts():
    declared = evidence.declared()
    assert [s["id"] for s in declared["scenarios"]] == [s.id for s in catalogue.SCENARIOS]
    for subset in ("fast", "full"):
        ids = evidence.declared_ids(declared, subset)
        counts = declared["counts"][subset]
        assert counts["scenarios"] == len(ids) > 0
        assert counts["invariant_checks"] == sum(len(catalogue.by_id()[i].invariants) for i in ids)
        assert counts["controls"] == len(declared["controls"]) == 4
    assert {c.scenario for c in catalogue.CONTROLS} <= set(evidence.declared_ids(declared, "fast"))


def test_the_harness_gate_is_well_formed_for_the_release_gate_logic():
    module = evidence.gate_retention()
    for subset in ("fast", "full"):
        gate = evidence.harness_gate(evidence.declared(), subset)
        assert module.expectation_problems(gate) == [] and gate["min_pass"] == len(gate["required"]) > 0


def test_every_declared_death_is_at_a_point_the_backend_says_it_has():
    import re
    patterns = [re.compile(re.escape(name).replace("<Type>", "[A-Za-z]+")) for name in backends.get("native").kill_points]
    points = {p.kill["point"] for s in catalogue.SCENARIOS for p in s.phases if p.kill}
    points |= {p.window[edge] for s in catalogue.SCENARIOS for p in s.phases if p.window for edge in ("open", "close")}
    assert points and not [p for p in points if not any(r.fullmatch(p) for r in patterns)]
