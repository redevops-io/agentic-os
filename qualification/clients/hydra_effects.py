"""Private-pipe Hydra exercise against a disposable, non-deduplicating SQLite provider.

Supply a fresh, isolated Code Mode v1 process for each start(). No production connector.
"""
import sqlite3
from contextlib import closing

from agentic_os.mission.reconcile import ReconciliationError
from qualification.clients.hydra_gateway import _exercise
from tests._mission_readback import VerifiedProvider
from tests.test_dispatch_safety import (
    COMMIT, KEY, Crash, MissionState, World, approve, assert_parked_and_not_resent, reconcile,
)


def exercise_write(root, start, mode):
    """Host-side synthetic approval precedes the single fixed callback."""
    if not __debug__:
        raise RuntimeError("qualification requires assertions")
    if mode not in ("normal", "interrupted", "lost_ack", "cancel"):
        raise ValueError("invalid scenario")
    world = World(root, approval=True)
    rt = world.boot()
    mission = world.mission(rt)
    rt.run(mission.id)
    assert not world.provider.count(COMMIT)
    path = root / "orders.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("create table orders (lease text, order_id text, units integer)")
    world.provider.results[COMMIT] = {"ok": True, "executed": True, "provider_ref": "p2"}

    def observe():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
            return reader.execute("select * from orders").fetchall()

    trace = []

    def dispatch(capability):
        if capability != COMMIT:
            return
        lid = world.provider.sent[-1][2]["lease_id"]

        def commit():
            with closing(sqlite3.connect(path)) as db:
                db.execute("insert into orders values (?, ?, ?)", (lid, "fixture-order", 19))
                db.commit()
            if mode == "interrupted":
                # Drop the private pipe while the daemon is awaiting the callback reply.
                trace.append("stored_before_reply")
                raise Crash()
            return 19

        def read_back():
            if observe() != [(lid, "fixture-order", 19)]:
                raise ValueError("missing or ambiguous order")
            return 19

        worker = start()
        if mode == "cancel":
            assert _exercise(worker, "commit_fixture", commit, read_back, cancel=True) is None
            assert worker.poll() == 0
            trace.append("cancelled_before_commit")
            raise Crash()
        _exercise(worker, "commit_fixture", commit, read_back)
        assert worker.poll() == 0
        if mode == "lost_ack":
            trace.append("verified_before_ack")
            raise TimeoutError("provider acknowledgement lost")

    world.provider.after = dispatch
    try:
        approve(rt, mission.id)
    except Crash:
        trace.append("interrupted")
        if mode not in ("interrupted", "cancel"):
            raise
    assert trace == {"normal": [], "interrupted": ["stored_before_reply", "interrupted"],
                     "cancel": ["cancelled_before_commit", "interrupted"],
                     "lost_ack": ["verified_before_ack"]}[mode]
    restarted = world.restart(mission.id)
    if mode != "normal":
        pending = assert_parked_and_not_resent(world, restarted, mission.id)
        lid = pending["lease_id"]

        def verify(reference, tenant, capability, digest, lease):
            meta = world.guard.lease(lid)["meta"]
            if (reference == "provider record r-1001" and tenant == "acme" and capability == COMMIT
                    and digest == meta["action_sha256"] and lease == lid and meta["mission_id"] == mission.id
                    and observe() == [(lid, "fixture-order", 19)]):
                return "applied"
            return "unknown"

        # An operator assertion alone cannot resolve the pending write.
        restarted._evidence_verifier = VerifiedProvider(lambda *args: "unknown", {}, "")
        try:
            reconcile(restarted, mission.id, pending["node_id"], True)
        except ReconciliationError:
            pass
        else:
            raise AssertionError("accepted unconfirmed outcome")
        assert_parked_and_not_resent(world, restarted, mission.id)

        if mode == "cancel":
            assert observe() == []
            assert world.provider.count(COMMIT) == 1
            return  # No provider receipt, no success or automatic retry.

        class OrderEvidence(VerifiedProvider):
            def read_back(self, *binding):
                if verify(*binding) != "applied":
                    raise ValueError("order evidence changed")
                return super().read_back(*binding)

        restarted._evidence_verifier = OrderEvidence(verify, {"ok": True, "executed": True}, "p2")
        reconcile(restarted, mission.id, pending["node_id"], True)
    restarted.run(mission.id)
    assert restarted._missions[mission.id].state is MissionState.SUCCEEDED
    assert world.provider.count(COMMIT) == 1 and len(observe()) == 1
    assert not world.guard.outstanding(KEY)
