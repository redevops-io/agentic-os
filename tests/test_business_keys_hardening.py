"""Business-key reconcile hardening (R-1 to R-5): nothing is reconciled while a handler may still run, a verdict and its release are one
ledger transaction, a late handler answer never overrides a verdict, evidence is bound by its canonical form only once it was shown to be
about the action, and a business-key value is an identifier (an allow-list of characters).

Real processes where the finding is about processes: a handler blocked in another process, ``os._exit`` inside the handler and inside the
verdict transaction, and an earlier kernel's half-done reconciliation. Synthetic ids; no network.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

from agentic_os.agent_gateway import GatewayStatus, HandlerResult
from agentic_os.agent_gateway import delegation_extensions as ext
from agentic_os.agent_gateway.business_keys import DUPLICATE, BusinessKeyError, BusinessKeys, business_digest, ledger_key
from tests.test_gateway_business_key import KEY, NOW, SUBMIT, Shop, _digest, _reconcile, _resolve, seal_for

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolation():
    ext._reset_for_tests()
    yield
    ext._reset_for_tests()


def _boom(request, envelope):
    raise ConnectionResetError("reset after send")


def _rows(s, state=None):
    return s.guard.ledger.leases_matching(ledger_key("shop-1"), state, kind="business")


def _worker(tmp_path, body, name):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path), str(tmp_path), str(ROOT)]


def _past_deadline(s):
    s.t = NOW + s.keys.handler_deadline_s


# ── R-1: no reconcile while the handler may still be running ─────────────────────────────────────────────────────────
_BLOCKED_WORKER = '''
import pathlib, sys, time
sys.path.insert(0, sys.argv[2])
from agentic_os.agent_gateway import HandlerResult
from tests.test_gateway_business_key import Shop
d = pathlib.Path(sys.argv[1])

def handler(request, envelope):
    (d / "entered").write_text("1")
    give_up = time.time() + 90
    while not (d / "go").exists() and time.time() < give_up:
        time.sleep(0.02)
    (d / "ran").write_text("1")
    return HandlerResult(True, {"accepted": True})

s = Shop(d, durable=True, handler=handler)
res = s.submit(s.customer_agent(), "k-1")
(d / "result").write_text(res.status.value)
'''


def _wait_for(path, seconds=60):
    until = time.time() + seconds
    while not path.exists() and time.time() < until:
        time.sleep(0.02)
    return path.exists()


def test_r1_a_handler_blocked_in_another_process_is_not_reconciled_and_its_late_answer_never_applies(tmp_path):
    proc = subprocess.Popen(_worker(tmp_path, _BLOCKED_WORKER, "blocked_worker.py"), cwd=str(ROOT), env=dict(os.environ),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert _wait_for(tmp_path / "entered"), proc.stderr.read() if proc.poll() is not None else "the handler did not start"
        ext._reset_for_tests()
        s = Shop(tmp_path, durable=True)
        assert s.states() == ["dispatched"]
        for ref in ("prov-ref-absent", "prov-ref-applied"):                  # either answer: the call may still be on its way
            with pytest.raises(BusinessKeyError, match="handler_may_be_running"):
                _reconcile(s, ref)
        assert s.states() == ["dispatched"] and "evidence_verdict" not in _rows(s)[0]["meta"]
        s.t = NOW + s.keys.handler_deadline_s - 1                               # one second before the deadline: still refused
        with pytest.raises(BusinessKeyError, match="handler_may_be_running"):
            _reconcile(s, "prov-ref-absent")
        assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}" and s.sent == []
        _past_deadline(s)                                                       # a handler that outlived its deadline is fenced off
        assert _reconcile(s, "prov-ref-absent") == "released"
        (tmp_path / "go").write_text("1")
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err[-2000:]
    finally:
        if proc.poll() is None:
            (tmp_path / "go").write_text("1")
            proc.communicate(timeout=120)
    assert (tmp_path / "ran").exists() and (tmp_path / "result").read_text() == "ok"
    row = _rows(s)[0]
    assert row["state"] == "released" and row["meta"]["evidence_verdict"] == "not_applied"
    assert "answered" not in row["meta"]                                        # the late answer did not apply


_CRASH_IN_HANDLER = '''
import os, pathlib, sys
sys.path.insert(0, sys.argv[2])
from tests.test_gateway_business_key import Shop
s = Shop(pathlib.Path(sys.argv[1]), durable=True, handler=lambda request, envelope: os._exit(3))
s.submit(s.customer_agent(), "k-1")
'''


def test_r1_after_a_crash_inside_the_handler_and_a_restart_reconcile_waits_for_the_deadline(tmp_path):
    proc = subprocess.run(_worker(tmp_path, _CRASH_IN_HANDLER, "crash_worker.py"), cwd=str(ROOT), env=dict(os.environ),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 3, proc.stderr[-2000:]
    ext._reset_for_tests()
    s = Shop(tmp_path, durable=True)                                            # the restart
    row = _rows(s, "dispatched")[0]
    assert row["meta"]["dispatched_at"] == NOW                                  # written with the dispatch
    with pytest.raises(BusinessKeyError, match="handler_may_be_running"):
        _reconcile(s, "prov-ref-absent")
    with pytest.raises(BusinessKeyError, match="outcome_unknown"):
        _resolve(s, "withdrawn", decided_by="workflow:claims", seal=seal_for(row["lease_id"], "withdrawn"))
    _past_deadline(s)
    assert _reconcile(s, "prov-ref-absent") == "released"
    assert s.submit(s.retailer_agent(), "r-1").ok and len(s.sent) == 1


def test_r1_the_verifier_is_not_asked_while_the_handler_may_run_and_an_unknown_action_reconciles_at_once():
    asked = []

    def verifier(ref, tenant, capability, digest, lease_id):
        asked.append(lease_id)
        return "not_applied"
    s = Shop(evidence=verifier)
    lease, _ = s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-1", subject="agent:retailer-bot")
    assert s.keys.dispatch(lease)
    with pytest.raises(BusinessKeyError, match="handler_may_be_running"):
        _reconcile(s, "prov-ref-1")
    assert asked == []
    assert s.keys.unknown(lease)                                                # the handler returned with a failure: not running
    assert _reconcile(s, "prov-ref-1") == "released" and asked == [lease]


def test_r1_a_row_an_earlier_kernel_dispatched_counts_from_its_last_update():
    s = Shop()
    lease, _ = s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-1", subject="agent:retailer-bot")
    assert s.guard.dispatch_once(lease)                                         # no dispatched_at, as an earlier kernel wrote it
    row = s.guard.lease(lease)
    assert "dispatched_at" not in row["meta"]
    s.t = row["updated"] + 1
    with pytest.raises(BusinessKeyError, match="handler_may_be_running"):
        _reconcile(s, "prov-ref-absent")
    s.t = row["updated"] + s.keys.handler_deadline_s
    assert _reconcile(s, "prov-ref-absent") == "released"


@pytest.mark.parametrize("bad", [0, 59.9, -1, float("inf"), float("nan"), True, "3600", None])
def test_r1_the_handler_deadline_is_a_finite_number_of_seconds_of_at_least_a_minute(bad):
    s = Shop()
    with pytest.raises(ValueError):
        BusinessKeys(s.guard, handler_deadline_s=bad)


def test_r1_the_handler_deadline_from_the_environment():
    from agentic_os.agent_gateway.business_keys import HANDLER_DEADLINE_S, handler_deadline_from_env
    assert handler_deadline_from_env(None) == handler_deadline_from_env("  ") == HANDLER_DEADLINE_S
    assert handler_deadline_from_env(" 900 ") == 900.0
    for bad in ("0", "59", "nan", "inf", "-5", "ten minutes"):
        with pytest.raises(ValueError):
            handler_deadline_from_env(bad)


def test_r1_only_an_unanswered_dispatched_lease_within_the_deadline_may_still_run():
    s = Shop()
    lease, _ = s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-1", subject="agent:retailer-bot")
    assert not s.keys.may_still_run(s.guard.lease(lease))                     # reserved: nothing was sent
    assert s.keys.dispatch(lease)
    assert s.keys.may_still_run(s.guard.lease(lease))
    assert s.keys.answered(lease)
    assert not s.keys.may_still_run(s.guard.lease(lease))                     # it answered: it no longer runs


def test_r1_dispatch_is_once_and_writes_dispatched_at_in_the_same_transaction():
    s = Shop()
    s.t = NOW + 5
    lease, _ = s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-1", subject="agent:retailer-bot")
    assert s.keys.dispatch(lease) and not s.keys.dispatch(lease)
    row = s.guard.lease(lease)
    assert row["state"] == "dispatched" and row["meta"]["dispatched_at"] == NOW + 5


# ── R-2: the verdict and the release are one transaction ────────────────────────────────────────────────────────────
_CRASH_IN_VERDICT_TX = '''
import os, pathlib, sys
sys.path.insert(0, sys.argv[2])
from agentic_os.mission.authority import SqliteLedger
from tests.test_gateway_business_key import Shop, _reconcile

def boom(request, envelope):
    raise ConnectionResetError("reset after send")

s = Shop(pathlib.Path(sys.argv[1]), durable=True, handler=boom)
s.submit(s.customer_agent(), "k-1")
ARMED = []
tx, transition_if = SqliteLedger._tx, SqliteLedger.lease_transition_if

def dying_tx(self, fn):
    def go(c):
        out = fn(c)
        if ARMED:
            os._exit(7)                       # inside the transaction, after its writes, before COMMIT
        return out
    return tx(self, go)

def armed_transition_if(self, *a, **k):
    ARMED.append(1)
    return transition_if(self, *a, **k)

SqliteLedger._tx, SqliteLedger.lease_transition_if = dying_tx, armed_transition_if
_reconcile(s, "prov-ref-absent")
'''


def test_r2_a_crash_inside_the_verdict_transaction_leaves_no_half_done_verdict(tmp_path):
    proc = subprocess.run(_worker(tmp_path, _CRASH_IN_VERDICT_TX, "verdict_worker.py"), cwd=str(ROOT), env=dict(os.environ),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 7, proc.stderr[-2000:]
    ext._reset_for_tests()
    s = Shop(tmp_path, durable=True)
    row = _rows(s)[0]
    assert row["state"] == "unknown" and "evidence_verdict" not in row["meta"]   # rolled back whole
    assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}" and s.sent == []
    assert _reconcile(s, "prov-ref-absent") == "released"                       # the same evidence, the same lease: allowed again
    assert s.submit(s.retailer_agent(), "r-2").ok and len(s.sent) == 1
    assert s.submit(s.retailer_agent(), "r-3").decision.reason == f"authority:{DUPLICATE}" and len(s.sent) == 1


_HALF_DONE_BY_AN_EARLIER_KERNEL = '''
import os, pathlib, sys
sys.path.insert(0, sys.argv[2])
from agentic_os.agent_gateway.business_keys import ledger_key
from tests.test_gateway_business_key import Shop

def boom(request, envelope):
    raise ConnectionResetError("reset after send")

s = Shop(pathlib.Path(sys.argv[1]), durable=True, handler=boom)
s.submit(s.customer_agent(), "k-1")
lease = s.guard.ledger.leases_matching(ledger_key("shop-1"), "unknown", kind="business")[0]["lease_id"]
# the earlier kernel's first step (the verdict), then the process dies before its second step (the release)
assert s.guard.annotate_if(lease, ("dispatched", "unknown"), ("evidence_verdict", "answered"), evidence_verdict="not_applied",
                           evidence_ref="prov-ref-absent", reconciled_by="person-ops-1")
os._exit(7)
'''


def test_r2_an_action_an_earlier_kernel_left_between_verdict_and_release_is_completed_once(tmp_path):
    proc = subprocess.run(_worker(tmp_path, _HALF_DONE_BY_AN_EARLIER_KERNEL, "half_worker.py"), cwd=str(ROOT), env=dict(os.environ),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 7, proc.stderr[-2000:]
    ext._reset_for_tests()
    s = Shop(tmp_path, durable=True)
    assert s.states() == ["unknown"]
    assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}" and s.sent == []
    with pytest.raises(BusinessKeyError, match="decider_not_verified"):
        _reconcile(s, "anything", decided_by="person-unknown")
    assert _reconcile(s, "prov-ref-other") == "released"                         # completes the recorded verdict; no new evidence used
    with pytest.raises(BusinessKeyError, match="no_unknown_action"):
        _reconcile(s, "prov-ref-other")
    assert s.submit(s.retailer_agent(), "r-2").ok and len(s.sent) == 1
    assert s.submit(s.retailer_agent(), "r-3").decision.reason == f"authority:{DUPLICATE}" and len(s.sent) == 1


@pytest.mark.parametrize("durable", [False, True])
def test_r2_the_conditional_transition_is_a_compare_and_set_on_both_ledgers(tmp_path, durable):
    from agentic_os.mission.authority import MemoryLedger, SqliteLedger
    ledger = SqliteLedger(str(tmp_path / "ledger.db")) if durable else MemoryLedger()
    refused, lease, held = ledger.reserve_attempt("call:x", "k", {"n": 1.0}, {"n": 1.0}, None, NOW, {"kind": "t"})
    assert refused is None and held is None
    assert ledger.lease_transition_if(lease, ("reserved",), (), "dispatched", dispatched_at=NOW)
    assert not ledger.lease_transition_if(lease, ("reserved",), (), "dispatched")              # once
    assert ledger.lease_annotate(lease, evidence_verdict="applied")
    assert not ledger.lease_transition_if(lease, ("dispatched",), ("evidence_verdict",), "released")
    assert ledger.lease_get(lease)["state"] == "dispatched" and ledger.used("k") == {"n": 1.0}
    assert not ledger.lease_transition_if(lease, ("unknown",), (), "released")                 # not in the state asked for
    assert ledger.lease_transition_if(lease, ("dispatched",), ("other",), "released", note="x")
    row = ledger.lease_get(lease)
    assert row["state"] == "released" and row["meta"]["note"] == "x" and row["meta"]["dispatched_at"] == NOW
    assert ledger.used("k") == {"n": 0.0}                                                      # the counters are returned
    with pytest.raises(ValueError):
        ledger.lease_transition_if(lease, ("released",), (), "settled")


def test_r2_a_failing_separate_release_cannot_strand_the_verdict(monkeypatch):
    s = Shop(handler=_boom)
    s.submit(s.customer_agent(), "k-1")

    def broken(*a, **k):
        raise RuntimeError("the release step is gone")
    monkeypatch.setattr(s.guard, "reconcile", broken)
    assert _reconcile(s, "prov-ref-absent") == "released"
    row = _rows(s)[0]
    assert row["state"] == "released" and row["meta"]["evidence_verdict"] == "not_applied"


# ── R-3: a late handler answer never overrides a verdict ──────────────────────────────────────────────────────────
def _running(s, answer):
    entered, release = threading.Event(), threading.Event()

    def slow(request, envelope):
        s.sent.append(dict(request.arguments))
        entered.set()
        assert release.wait(20)
        return answer
    s.handler = slow
    t = threading.Thread(target=lambda: s.submit(s.customer_agent(), "k-1"))
    t.start()
    assert entered.wait(20)
    return t, release


def test_r3_a_late_not_applied_answer_never_overrides_a_recorded_applied():
    s = Shop()
    t, release = _running(s, HandlerResult(False, error="window closed", not_applied=True))
    _past_deadline(s)
    assert _reconcile(s, "prov-ref-applied") == "open"
    release.set()
    t.join(20)
    lease = s.open_lease()
    assert lease and s.states() == ["dispatched"]
    assert s.guard.lease(lease)["meta"]["evidence_verdict"] == "applied"
    assert s.submit(s.retailer_agent(), "r-1").decision.reason == f"authority:{DUPLICATE}" and len(s.sent) == 1


def test_r3_a_late_failure_after_applied_does_not_move_the_action_to_unknown():
    s = Shop()
    t, release = _running(s, HandlerResult(False, error="timeout"))
    _past_deadline(s)
    assert _reconcile(s, "prov-ref-applied") == "open"
    release.set()
    t.join(20)
    assert s.states() == ["dispatched"] and s.open_lease()


def test_r3_a_late_ok_after_not_applied_does_not_reopen_the_released_action():
    s = Shop()
    t, release = _running(s, HandlerResult(True, {"accepted": True}))
    _past_deadline(s)
    assert _reconcile(s, "prov-ref-absent") == "released"
    release.set()
    t.join(20)
    row = _rows(s)[0]
    assert row["state"] == "released" and "answered" not in row["meta"] and s.open_lease() == ""


def test_r3_give_back_and_unknown_are_compare_and_sets_on_no_verdict():
    s = Shop()
    lease, _ = s.keys.claim("shop-1", SUBMIT, _digest(), request_id="q-1", subject="agent:retailer-bot")
    assert s.keys.dispatch(lease)
    assert s.guard.annotate_if(lease, ("dispatched",), ("evidence_verdict",), evidence_verdict="applied")
    assert not s.keys.give_back(lease, True) and not s.keys.unknown(lease) and not s.keys.answered(lease)
    assert s.guard.lease(lease)["state"] == "dispatched"


# ── R-4: evidence is bound by its canonical form, and only once it was shown to be about the action ─────────────────────
@pytest.mark.parametrize("variant", ["r1", "R1 ", " R1", "R1​", "Ｒ１", "ｒ１", "R 1", "R 1"])
def test_r4_a_respelled_reference_is_the_same_reference(variant):
    s = Shop(handler=_boom, evidence=lambda ref, *a: "not_applied")             # a lease-agnostic verifier that normalises
    s.submit(s.customer_agent(), "k-1")
    assert _reconcile(s, "R1") == "released"
    s.submit(s.customer_agent(), "k-2")
    with pytest.raises(BusinessKeyError, match="evidence_reused"):
        _reconcile(s, variant)
    assert s.states() == ["released", "unknown"]


def test_r4_the_raw_reference_and_who_named_it_are_kept():
    s = Shop(handler=_boom, evidence=lambda ref, *a: "not_applied")
    s.submit(s.customer_agent(), "k-1")
    assert _reconcile(s, " Prov-Ref​-1 ") == "released"
    row = _rows(s)[0]
    assert row["meta"]["evidence_ref"] == " Prov-Ref​-1 " and row["meta"]["evidence_key"] == "prov-ref-1"
    bound = s.guard.ledger.leases_matching("business-evidence:shop-1", None, kind="business_evidence")
    assert len(bound) == 1 and bound[0]["meta"]["evidence_ref"] == " Prov-Ref​-1 " and bound[0]["meta"]["named_by"] == "person-ops-1"


@pytest.mark.parametrize("ref", ["​", " ​⁠ ", "️", "　"])
def test_r4_a_reference_of_invisible_characters_names_no_evidence(ref):
    s = Shop(handler=_boom, evidence=lambda *a: "not_applied")
    s.submit(s.customer_agent(), "k-1")
    with pytest.raises(BusinessKeyError, match="evidence_required"):
        _reconcile(s, ref)


def test_r4_a_person_cannot_burn_another_actions_evidence():
    """Insider ref burning: a verified person names action B's evidence while reconciling action A. A conforming verifier says that
    evidence is not about A (inconclusive), and nothing is bound: B's evidence still reconciles B."""
    book = {}

    def verifier(ref, tenant, capability, digest, lease_id):
        rec = book.get(ref.strip().casefold())
        return rec[1] if rec and rec[0] == lease_id else "inconclusive"
    s = Shop(handler=_boom, evidence=verifier)
    s.submit(s.customer_agent(), "k-1")
    s.submit(s.retailer_agent(), "r-1", order_id="ord-2002")
    lease_a = s.keys._unknown_rows("shop-1", SUBMIT, _digest())[0]["lease_id"]
    digest_b = _digest(order_id="ord-2002")
    lease_b = s.keys._unknown_rows("shop-1", SUBMIT, digest_b)[0]["lease_id"]
    book["prov-b"] = (lease_b, "not_applied")
    with pytest.raises(BusinessKeyError, match="evidence_inconclusive"):
        _reconcile(s, "prov-b")                                                 # named for A
    assert s.keys.reconcile_unknown(tenant="shop-1", capability=SUBMIT, digest=digest_b, evidence_ref="prov-b",
                                    decided_by="person-ops-1") == "released"
    assert s.guard.lease(lease_a)["state"] == "unknown"


# ── R-5: a business-key value is an identifier ─────────────────────────────────────────────────────────────────────
INVISIBLE = ["︀", "️", "\U000e0100", "͏", "́", "̸", "឴", "឵", "᠋", "⵿",
             "ᅟ", "ᅠ", "ㅤ", "ﾠ", "⠀", " ", " ", " "]


def _key(order_id):
    return business_digest(SUBMIT, {"order_id": order_id, "claim_type": "c", "line_ids": ["1"]}, KEY)


@pytest.mark.parametrize("ch", INVISIBLE, ids=[f"U+{ord(c):04X}" for c in INVISIBLE])
@pytest.mark.parametrize("where", ["end", "inside"])
def test_r5_marks_fillers_the_braille_blank_and_odd_separators_are_refused(ch, where):
    value = "ord-1001" + ch if where == "end" else "ord-" + ch + "1001"
    with pytest.raises(BusinessKeyError) as e:
        _key(value)
    padding = where == "end" and ch != ch.strip()                               # trailing white space is refused as padding first
    assert e.value.code == ("business_key_invalid" if padding else "business_key_invisible_character")


@pytest.mark.parametrize("value", ["ord€1001", "ord✓1001", "ord1001", "ord<1001>", "ord=1001", "ord$1001", "ordΣ1→"])
def test_r5_a_character_outside_the_allow_list_is_refused(value):
    with pytest.raises(BusinessKeyError) as e:
        _key(value)
    assert e.value.code == "business_key_character_not_allowed"


@pytest.mark.parametrize("value", ["ORD-1001", "2024/12/001", "A.B_c:1#2@x+y&z'", "заказ-1", "注文1001",
                                   "ord 1001", "café", "²Ⅰ"])
def test_r5_ordinary_order_ids_are_accepted(value):
    assert _key(value).startswith("bk-")


def test_r5_spaces_a_no_break_space_is_the_space_and_two_in_a_row_are_refused():
    assert _key("ord 1001") == _key("ord 1001") == _key("ord 1001")
    with pytest.raises(BusinessKeyError) as e:
        _key("ord  1001")
    assert e.value.code == "business_key_invalid"


@pytest.mark.parametrize("ch", ["́", "ㅤ", "⠀", "️"])
def test_r5_through_the_gateway_a_variant_is_refused_and_the_handler_runs_once(ch):
    s = Shop()
    assert s.submit(s.retailer_agent(), "r-0").ok
    res = s.submit(s.retailer_agent(), "r-1", order_id="ord-1001" + ch)
    assert res.status is GatewayStatus.ERROR and res.error == "invalid_arguments: business_key_invisible_character"
    res = s.submit(s.retailer_agent(), "r-2", line_ids=["l1", "l2" + ch])
    assert res.status is GatewayStatus.ERROR and len(s.sent) == 1
