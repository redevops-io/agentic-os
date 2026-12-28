"""A keyed write that has executed is not sent again: not after a restart, not from a second process, and not after any amount of time.

The gateway runs in its own processes over one authority database. Effects are counted by the observer of ``tests/runtime_faults``, a separate
process that records what reaches it; nothing the gateway says about itself is counted. Each process starts with an empty idempotency store,
which is what a restart leaves."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from agentic_os.agent_gateway import (
    AgentGateway, CapabilityKind, CapabilityManifest, CapabilityRegistry, GatewayPrincipal, GatewayRequest, GatewayStatus, HandlerResult, RiskTier)
from agentic_os.agent_gateway.idempotency import InMemoryIdempotencyStore
from agentic_os.mission.authority import (
    UNSENT_ATTEMPT_S, AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant, MemoryEnvelopeStore, MemoryLedger, SqliteEnvelopeStore, SqliteLedger)
from agentic_os.overlays import Principal

ROOT = Path(__file__).resolve().parents[1]
KEY = "acme:agent"
EVIDENCE = {"kind": "provider_record", "reference": "provider dashboard, no refund for this key"}


def grant(store, now):
    store.put(AuthorityEnvelope(tenant="acme", principal="agent", mission_id=KEY, issued_at=now, expires_at=now + 10 * 86400,
                                grants=(Grant("billing.refund", max_tier=1, amount_param="amount", max_total_amount=1000),),
                                budget=AutonomyBudget(usd=5, max_actions=50)))


def gateway(guard, handler, declares="", **kw):
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("billing.refund", "refund", CapabilityKind.DIRECT, permissions=("billing.refund",),
                                    risk_tier=RiskTier.BOUNDED_WRITE, side_effecting=True, idempotency=declares, provider="p"), handler)

    class Approved:
        def is_satisfied(self, request, manifest):
            return True
    return AgentGateway(registry=reg, authorize=lambda p, perm: True, approvals=Approved(), authority=guard, **kw)


def request(key="k1", amount=40, **kw):
    return GatewayRequest(GatewayPrincipal(Principal("agent", "service", (), "acme")), "billing.refund",
                          {"invoice": "INV-1", "amount": amount}, idempotency_key=key, **kw)


# ── in one process: every gateway below starts with nothing remembered ────────────────────────────────────────────────────────────────
class World:
    def __init__(self, kind, tmp_path):
        self.now, self.sends, self.fail = time.time(), [], False
        self.db = str(tmp_path / "authority.db")
        self.mem = (MemoryEnvelopeStore(), MemoryLedger()) if kind == "memory" else None
        grant(self.stores()[0], self.now)

    def stores(self):
        return self.mem or (SqliteEnvelopeStore(self.db), SqliteLedger(self.db + ".usage"))

    def start(self, **kw):
        guard = AuthorityGuard(*self.stores(), clock=lambda: self.now)
        return gateway(guard, self.handle, **kw), guard

    def handle(self, req, env):
        self.sends.append(dict(req.arguments))
        if self.fail:
            raise TimeoutError("no reply")
        return HandlerResult(ok=True, output={"ok": True, "secret": "result-value"})


@pytest.fixture(params=["memory", "sqlite"])
def w(request, tmp_path):
    return World(request.param, tmp_path)


def test_a_repeat_after_a_restart_is_refused_and_says_so_to_the_caller(w):
    assert w.start()[0].invoke(request()).ok
    gw, guard = w.start()
    again = gw.invoke(request())
    assert again.status is GatewayStatus.DENIED and again.decision.reason == "authority:already_executed" and len(w.sends) == 1
    assert "already ran" in again.client_view()["reason"]
    assert guard.ledger.used(KEY)["g0:calls"] == 1 and guard.outstanding(KEY) == []             # the refusal consumed nothing


def test_no_result_is_kept_in_the_ledger(w):
    w.start()[0].invoke(request())
    _, guard = w.start()
    (rec,) = guard.ledger.leases_matching(KEY)
    assert rec["state"] == "settled" and "result-value" not in json.dumps(rec)


def test_different_arguments_under_the_same_key_are_a_conflict_after_a_restart(w):
    w.start()[0].invoke(request())
    r = w.start()[0].invoke(request(amount=41))
    assert r.status is GatewayStatus.ERROR and r.error == "idempotency_conflict" and len(w.sends) == 1


def test_a_capability_whose_own_store_enforces_the_key_is_asked_again(w):
    for n in (1, 2, 3):
        assert w.start(declares="provider-enforced")[0].invoke(request()).ok and len(w.sends) == n      # it answers with what it already has
    assert w.start(declares="provider-enforced")[0].invoke(request(amount=41)).error == "idempotency_conflict"
    w.fail = True
    w.start(declares="provider-enforced")[0].invoke(request())
    w.fail = False
    assert w.start(declares="provider-enforced")[0].invoke(request()).decision.reason == "authority:outcome_unknown" and len(w.sends) == 4
    assert w.start(declares="marker-reconciled")[0].invoke(request("k2")).ok                        # nothing else is exempt
    assert w.start(declares="marker-reconciled")[0].invoke(request("k2")).decision.reason == "authority:already_executed"


def test_another_key_is_another_action(w):
    w.start()[0].invoke(request("k1"))
    assert w.start()[0].invoke(request("k2")).ok and len(w.sends) == 2


def test_the_end_of_the_stores_time_to_live_does_not_reopen_the_call(w):
    clock = [0.0]
    gw, _ = w.start(idempotency=InMemoryIdempotencyStore(ttl_s=60, clock=lambda: clock[0]))
    assert gw.invoke(request()).ok and gw.invoke(request()).ok                                  # the second is replayed
    clock[0], w.now = 10 * 60.0, w.now + 9 * 86400
    assert gw.invoke(request()).decision.reason == "authority:already_executed" and len(w.sends) == 1


def test_a_result_that_cannot_be_stored_does_not_reopen_the_call(w):
    class Broken(InMemoryIdempotencyStore):
        def complete(self, *a):
            raise OSError("disk full")
    gw, _ = w.start(idempotency=Broken())
    assert gw.invoke(request()).ok
    assert gw.invoke(request()).decision.reason == "authority:already_executed" and len(w.sends) == 1


def test_an_attempt_known_to_have_failed_is_retried_once_it_is_released(w):
    w.fail = True
    gw, _ = w.start()
    assert gw.invoke(request()).status is GatewayStatus.ERROR
    w.fail = False
    gw, guard = w.start()
    assert gw.invoke(request()).decision.reason == "authority:outcome_unknown" and len(w.sends) == 1
    (held,) = gw.unresolved_calls(KEY)
    gw.evidence_verifier = lambda *_: "not_applied"
    gw.reconcile_call(held["lease_id"], executed=False, evidence=EVIDENCE, actor="ops@acme", reason="no refund exists for this key")
    assert gw.invoke(request()).ok and len(w.sends) == 2
    assert w.start()[0].invoke(request()).decision.reason == "authority:already_executed" and len(w.sends) == 2
    states = sorted((r["lease_id"].rsplit(":a")[-1], r["state"]) for r in guard.ledger.leases_matching(KEY))
    assert states == [("000000001", "released"), ("000000002", "settled")]                      # the resolution of the first stays on record


def test_an_outcome_confirmed_as_executed_is_not_sent_again(w):
    w.fail = True
    gw, _ = w.start()
    gw.invoke(request())
    (held,) = gw.unresolved_calls(KEY)
    from tests._mission_readback import VerifiedProvider
    gw.evidence_verifier = VerifiedProvider(lambda *_: "applied", {"ok": True, "provider_object_id": "obj_1"})
    gw.reconcile_call(held["lease_id"], executed=True, evidence=EVIDENCE, actor="ops@acme", reason="the refund is in the dashboard")
    w.fail = False
    assert gw.invoke(request()).decision.reason == "authority:already_executed" and len(w.sends) == 1


def test_a_call_settled_under_a_request_id_by_an_earlier_release_is_recognised(w):
    gw, guard = w.start()
    real = guard.authorize
    guard.authorize = lambda *a, once="", **kw: real(*a, **kw)                                  # how reservations were named before
    req = request()
    assert gw.invoke(req).ok and guard.lease(req.request_id)["state"] == "settled"
    gw2, _ = w.start()
    assert gw2.invoke(request()).decision.reason == "authority:already_executed"
    assert gw2.invoke(request(amount=41)).error == "idempotency_conflict" and len(w.sends) == 1


def earlier_release(guard):
    real = guard.authorize
    guard.authorize = lambda *a, once="", repeatable=False, **kw: real(*a, **kw)
    return guard


@pytest.mark.parametrize("key", ["cafe\u0301", 7])
def test_a_key_the_earlier_release_recorded_as_given_is_recognised(w, key):
    gw, guard = w.start()
    earlier_release(guard)
    assert gw.invoke(request(key)).ok
    assert w.start()[0].invoke(request(key)).decision.reason == "authority:already_executed" and len(w.sends) == 1


def test_a_write_made_by_the_earlier_release_after_a_downgrade_is_recognised(w):
    class NoBudget:
        def check(self, principal, manifest):
            return False, "rate", ()
    w.start(budget=NoBudget())[0].invoke(request())                                              # leaves a released attempt
    gw, guard = w.start()
    earlier_release(guard)
    assert gw.invoke(request()).ok
    assert w.start()[0].invoke(request()).decision.reason == "authority:already_executed" and len(w.sends) == 1


def test_a_write_already_being_sent_under_the_same_request_is_not_sent_again(w):
    gw, _ = w.start()
    inner = []

    def handler(req, env):
        w.sends.append(1)
        if len(w.sends) == 1:
            inner.append(gw.invoke(request(None, request_id="r-1")))
        return HandlerResult(ok=True, output={})
    gw.registry._handlers["billing.refund"] = handler
    assert gw.invoke(request(None, request_id="r-1")).ok
    assert inner[0].decision.reason == "authority:outcome_unknown" and len(w.sends) == 1


# ── the ledger itself ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def s(tmp_path):
    return World("sqlite", tmp_path)


def lose(s, how):
    if how == "without its table":
        with SqliteLedger(s.db + ".usage")._conn() as c:
            c.execute("DROP TABLE leases")
        return
    for end in ("", "-wal", "-shm"):
        Path(s.db + ".usage" + end).unlink(missing_ok=True)
    if how == "emptied":
        Path(s.db + ".usage").touch()
    elif how == "from another installation":
        SqliteLedger(s.db + ".other")
        Path(s.db + ".other").rename(s.db + ".usage")


@pytest.mark.parametrize("how", ["missing", "emptied", "without its table", "from another installation"])
def test_without_the_ledger_it_was_used_with_keyed_writes_are_refused_until_an_operator_accepts_the_loss(s, how, caplog):
    def accept(reason):                                                                          # the documented command
        return subprocess.run([sys.executable, "-m", "agentic_os.mission.reconcile", "--db", s.db, "accept-ledger", "--by", "ops@acme",
                               "--reason", reason], env={**os.environ, "PYTHONPATH": str(ROOT)}, cwd=ROOT, capture_output=True).returncode
    assert s.start()[0].invoke(request()).ok
    lose(s, how)
    for key in ("k1", "k2"):                                                                     # for as long as it takes, across restarts
        gw, guard = s.start()
        assert gw.invoke(request(key)).decision.reason == "authority:ledger_replaced" and len(s.sends) == 1
    assert "accept-ledger" in caplog.text
    assert accept("x") == 2 and s.start()[0].invoke(request("k2")).decision.reason == "authority:ledger_replaced"
    assert accept("the volume was lost, effects checked") == 0 and accept("the volume was lost, effects checked") == 1
    assert gw.invoke(request("k2")).ok and len(s.sends) == 2                                     # also in the process that was refused
    assert s.start()[0].invoke(request("k2")).decision.reason == "authority:already_executed"
    assert SqliteEnvelopeStore(s.db).verify()["status"] == "ok"


def test_the_ledger_lost_under_a_running_gateway(s):
    gw, _ = s.start()
    assert gw.invoke(request()).ok
    gw2, _ = s.start()
    lose(s, "missing")
    assert gw2.invoke(request()).error == "gateway_error"
    assert s.start()[0].invoke(request()).decision.reason == "authority:ledger_replaced" and len(s.sends) == 1


def test_processes_that_start_a_new_installation_together_share_one_ledger(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    for n in range(10):
        db = str(tmp_path / f"{n}.db")
        SqliteEnvelopeStore(db)
        sqlite3.connect(db + ".usage").execute("PRAGMA journal_mode=WAL")          # SQLite can refuse to switch a new file for two at once
        with ThreadPoolExecutor(8) as pool:
            guards = list(pool.map(lambda _: AuthorityGuard(SqliteEnvelopeStore(db), SqliteLedger(db + ".usage")), range(8)))
        assert not any(g.ledger_replaced() for g in guards)


def test_data_from_an_earlier_release_is_taken_over_without_a_manual_step(s):
    gw, guard = s.start()
    earlier_release(guard)
    assert gw.invoke(request()).ok
    with sqlite3.connect(s.db + ".usage") as c:                                                  # as an earlier release leaves it
        c.execute("DROP TABLE ledger")
    with sqlite3.connect(s.db) as c:
        c.execute("DELETE FROM authority_log WHERE kind='ledger'")
    Path(s.db + ".chain").unlink()
    assert s.start()[0].invoke(request()).decision.reason == "authority:already_executed"
    assert s.start()[0].invoke(request("k2")).ok and len(s.sends) == 2


def test_a_refusal_before_dispatch_leaves_the_key_usable(w):
    class NoBudget:
        def check(self, principal, manifest):
            return False, "rate", ()
    gw, _ = w.start(budget=NoBudget())
    for _ in range(3):
        assert gw.invoke(request()).decision.reason == "budget:rate"
    assert w.start()[0].invoke(request()).ok and len(w.sends) == 1


def test_a_process_that_stopped_before_sending_holds_the_key_only_for_a_while(w):
    gw, guard = w.start()
    late: list = []

    class Stops:                                            # stopped between the reservation and the send, and comes back much later
        def check(self, principal, manifest):
            if not late:
                late.append("held")
                assert w.start()[0].invoke(request()).error == "idempotency_in_progress" and w.sends == []
                w.now += UNSENT_ATTEMPT_S
                assert w.start()[0].invoke(request()).ok
            return True, "", ()
    gw.budget = Stops()
    r = gw.invoke(request())
    assert r.status is GatewayStatus.ERROR and r.error == "idempotency_in_progress" and len(w.sends) == 1   # its own reservation is gone
    assert guard.outstanding(KEY) == []


def test_a_reused_request_id_sends_a_write_without_a_key_once(w):
    gw, _ = w.start()
    assert gw.invoke(request(None, request_id="r-1")).ok
    assert gw.invoke(request(None, request_id="r-1")).status is GatewayStatus.DENIED and len(w.sends) == 1


def test_the_reservation_of_a_request_can_be_found(w):
    gw, guard = w.start()
    keyed, plain = request(), request(None)
    gw.invoke(keyed)
    gw.invoke(plain)
    assert gw.reservation(keyed.request_id)["meta"]["idempotency_key"] == "k1" and guard.lease(keyed.request_id) is None
    assert gw.reservation(plain.request_id)["lease_id"] == plain.request_id and gw.reservation("no-such-request") is None


# ── across processes, counted by the observer ─────────────────────────────────────────────────────────────────────────────────────────
def child(spec):
    """One gateway process: wait for the start signal, make one call, print what the caller was told."""
    guard = AuthorityGuard(SqliteEnvelopeStore(spec["db"]), SqliteLedger(spec["db"] + ".usage"))
    if spec["unguarded"]:
        real = guard.authorize
        guard.authorize = lambda *a, once="", **kw: real(*a, **kw)

    def handler(req, env):
        body = json.dumps({"capability": req.capability, "inputs": {}, "idempotency_key": req.idempotency_key}).encode()
        with urllib.request.urlopen(urllib.request.Request(spec["url"] + "/invoke", body), timeout=20) as r:
            return HandlerResult(ok=True, output=json.load(r)["result"])
    gw = gateway(guard, handler)
    Path(spec["ready"]).touch()
    while not os.path.exists(spec["go"]):
        time.sleep(0.001)
    r = gw.invoke(request(amount=spec["amount"]))
    print(json.dumps({"status": r.status.value, "reason": r.error or r.decision.reason}))


@pytest.fixture
def observer(tmp_path):
    ready, journal = tmp_path / "observer.json", tmp_path / "observer.jsonl"
    proc = subprocess.Popen([sys.executable, "-I", "-S", str(ROOT / "tests/runtime_faults/observer.py"), "--journal", str(journal),
                             "--ready", str(ready)], env={"W0_CONTROL_TOKEN": "t", **{k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}})   # Windows sockets need it
    try:
        deadline = time.time() + 20
        while not ready.exists():
            assert proc.poll() is None and time.time() < deadline
            time.sleep(0.02)
        yield (f"http://127.0.0.1:{json.loads(ready.read_text())['provider_port']}",
               lambda: sum(json.loads(line)["event"] == "received" for line in journal.read_text().splitlines()))
    finally:
        proc.kill()
        proc.wait()


def run_processes(tmp_path, url, n, *, amount=40, unguarded=False):
    db, go = str(tmp_path / "authority.db"), tmp_path / f"go-{time.monotonic_ns()}"
    if not os.path.exists(db):
        grant(SqliteEnvelopeStore(db), time.time())
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    specs = [dict(db=db, url=url, go=str(go), ready=f"{go}.{i}", amount=amount, unguarded=unguarded) for i in range(n)]
    procs = [subprocess.Popen([sys.executable, __file__, json.dumps(s)], stdout=subprocess.PIPE, text=True, env=env, cwd=ROOT) for s in specs]
    deadline = time.time() + 60
    while not all(os.path.exists(s["ready"]) for s in specs):
        assert all(p.poll() is None for p in procs) and time.time() < deadline
        time.sleep(0.01)
    go.touch()
    return [json.loads(p.communicate(timeout=60)[0].splitlines()[-1]) for p in procs]


def test_a_restarted_gateway_process_reaches_the_provider_once(tmp_path, observer):
    url, effects = observer
    assert run_processes(tmp_path, url, 1) == [{"status": "ok", "reason": "permitted"}]
    assert run_processes(tmp_path, url, 1) == [{"status": "denied", "reason": "authority:already_executed"}]
    assert run_processes(tmp_path, url, 1, amount=41) == [{"status": "error", "reason": "idempotency_conflict"}]
    assert effects() == 1


def test_concurrent_gateway_processes_reach_the_provider_once(tmp_path, observer):
    url, effects = observer
    out = run_processes(tmp_path, url, 4)
    assert effects() == 1 and [r["status"] for r in out].count("ok") == 1
    assert {r["reason"] for r in out} <= {"permitted", "authority:already_executed", "authority:outcome_unknown", "idempotency_in_progress"}


def test_negative_control_without_the_guard_the_observer_sees_the_second_send(tmp_path, observer):
    url, effects = observer
    run_processes(tmp_path, url, 1, unguarded=True)
    assert run_processes(tmp_path, url, 1, unguarded=True)[0]["status"] == "ok" and effects() == 2


if __name__ == "__main__":
    child(json.loads(sys.argv[1]))


def test_a_custom_ledger_that_cannot_identify_itself_refuses_keyed_writes_and_does_not_stop_the_process(tmp_path):
    class Custom:
        durable = True

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            if name == "identity":
                raise AttributeError(name)
            return getattr(self._inner, name)
    store, sent = SqliteEnvelopeStore(str(tmp_path / "a.db")), []
    grant(store, time.time())
    gw = gateway(AuthorityGuard(store, Custom(SqliteLedger(str(tmp_path / "a.db.usage")))), lambda req, env: sent.append(1) or HandlerResult(ok=True))
    assert gw.invoke(request()).decision.reason == "authority:ledger_replaced" and not sent


def test_two_calls_that_return_the_same_unused_reservations_at_once_are_both_answered(tmp_path):
    class TakenMeanwhile(list):
        def __len__(self):
            return 2

        def pop(self, *a):
            raise IndexError("pop from empty list")
    store, sent = SqliteEnvelopeStore(str(tmp_path / "a.db")), []
    grant(store, time.time())
    gw = gateway(AuthorityGuard(store, SqliteLedger(str(tmp_path / "a.db.usage"))), lambda req, env: sent.append(1) or HandlerResult(ok=True))
    gw.unsent = TakenMeanwhile()
    assert gw.invoke(request()).status is GatewayStatus.OK and sent == [1]
