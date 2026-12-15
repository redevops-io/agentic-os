"""HubSpot deal-to-cash: duplicate suppression across restarts, and what an UNCERTAIN write may and may not lead to.

Same stateful fake HubSpot as test_hubspot_deal_to_cash.py (a real ``HubSpotAdapter`` over it, so the read-back is a real second request).
A "restart" here is a NEW journal object opened on the same file, a NEW adapter and a NEW executor: nothing in memory survives, only the
durable log and the (fake) HubSpot. The live equivalent (separate OS processes against the developer test account) is recorded in
docs/connectors/hubspot-live-evidence-2026-12-12.md.

Three things are kept apart:
  (a) a write that was VERIFIED: replayed after a restart, the recorded outcome is returned after a fresh read-back, nothing is sent;
  (b) a write that was SENT and never confirmed (response lost, 5xx, process killed): NOT repeated on suspicion; looked up; confirmed,
      established as not done by a COMPLETED lookup after the quiet period, or refused until a person resolves it with evidence;
  (c) approval binding, the independent read-back and the execution receipt stay intact on every one of those paths.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

import pytest

pytest.importorskip("redevops_connectors")
from redevops_connectors import InMemorySecretResolver, Response  # noqa: E402
from redevops_connectors.providers.hubspot import HubSpotAdapter  # noqa: E402

from agentic_os.integrations.business import VerificationState  # noqa: E402
from agentic_os.integrations.business import deal_to_cash as D  # noqa: E402
from agentic_os.integrations.business import deal_to_cash_run as R  # noqa: E402
from agentic_os.integrations.business.deal_to_cash_journal import DealToCashJournal  # noqa: E402
from agentic_os.integrations.business.data_use_gate import DataUseGate  # noqa: E402
from agentic_os.integrations.execution import AdapterRegistry  # noqa: E402
from tests.test_hubspot_deal_to_cash import TOKEN, FakeHubSpot, approve, run_investigate, rig  # noqa: E402


class Crash(BaseException):
    """The process is killed: not an Exception, so nothing in the executor can 'handle' it."""


class Flaky(FakeHubSpot):
    """The first write after ``arm(mode)`` is lost: ``lost_response`` (applied, answer lost), ``lost_request`` (never applied, answer lost),
    ``crash_after`` (applied, then the process dies), ``crash_before`` (the process dies before the request arrives)."""

    def __init__(self) -> None:
        super().__init__()
        self.mode = None

    def arm(self, mode: str) -> None:
        self.mode = mode

    def request(self, method, url, *, headers=None, body=None, timeout=30.0):
        is_write = method.upper() in ("POST", "PATCH") and not re.search(r"/search$|/batch/read$|/associations/", url.split("?")[0])
        if not (self.mode and is_write):
            return super().request(method, url, headers=headers, body=body, timeout=timeout)
        mode, self.mode = self.mode, None
        if mode in ("lost_request", "crash_before"):
            self.calls.append({"method": method.upper(), "url": url, "headers": {}, "body": None})
            if mode == "crash_before":
                raise Crash()
            return Response(599, json={})
        resp = super().request(method, url, headers=headers, body=body, timeout=timeout)       # applied
        if mode == "crash_after":
            raise Crash()
        return Response(599, json={})


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def process(fake: FakeHubSpot, path: Path, clock: Clock, *, allow=("crm.task.create", "commerce.invoice.draft.create"), quiet=30.0):
    """One 'process': its own adapter, registry, journal handle and executor over the SAME durable file and the SAME HubSpot."""
    res = InMemorySecretResolver()
    res.put("hubspot:token", {"access_token": TOKEN})
    adapter = HubSpotAdapter(transport=fake, resolver=res, credential_ref="hubspot:token", sleep=lambda s: None)
    reg = AdapterRegistry()
    reg.register(adapter)
    gate = DataUseGate()
    ctx = R.DataUseContext(gate, customer_authorised=True)
    journal = DealToCashJournal.at(str(path), clock=clock)
    return gate, ctx, reg, journal, (lambda tags: R.DealToCashExecutor(reg, ctx, tags, allow_unverified=allow, journal=journal,
                                                                       quiet_period_s=quiet, clock=clock))


def proposals(fake):
    fk, adapter, reg, gate, ctx, source, _ = rig(fake)
    rep = run_investigate(source, gate)
    task = next(p for p in rep.proposals if p.kind == D.KIND_TASK and p.deal_ref == "502")
    upd = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE and p.deal_ref == "501")
    return rep, task, upd


def posts(fake, frag="/crm/v3/objects/tasks"):
    return len([c for c in fake.writes("POST", frag) if c["url"].split("?")[0].endswith(frag)])      # not the batch/read or search calls


# ═══ (a) a verified write is replayed after a restart ═══════════════════════════════════════════════════
def test_a_verified_task_is_replayed_after_a_restart_with_no_second_write(tmp_path):
    fake, clock, path = FakeHubSpot(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, j1, mk1 = process(fake, path, clock)
    first = mk1(rep.bundle.tags).execute(task, approve(task))
    assert first.status == R.EXECUTED_VERIFIED and posts(fake) == 1 and len(fake.tasks) == 1
    n_calls = len(fake.calls)
    _, _, _, j2, mk2 = process(fake, path, clock)                               # a restart: new journal handle, adapter, executor
    again = mk2(rep.bundle.tags).execute(task, approve(task))
    assert again.status == R.DUPLICATE_SUPPRESSED and again.done and again.verification is VerificationState.VERIFIED
    assert again.provider_object_id == first.provider_object_id
    assert posts(fake) == 1 and len(fake.tasks) == 1                             # no second write
    new = fake.calls[n_calls:]
    assert [c["method"] for c in new if c["method"] != "GET"] == [] and any("/tasks/" in c["url"] for c in new)   # only a fresh read-back GET
    assert j2.get(task.idempotency_key).state == "verified" and j2.verify_chain()


def test_a_verified_deal_update_is_replayed_after_a_restart_instead_of_failing_the_precondition(tmp_path):
    fake, clock, path = FakeHubSpot(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, _, mk1 = process(fake, path, clock)
    assert mk1(rep.bundle.tags).execute(upd, approve(upd)).status == R.EXECUTED_VERIFIED
    patches = len(fake.writes("PATCH", "/deals/"))
    _, _, _, _, mk2 = process(fake, path, clock)
    again = mk2(rep.bundle.tags).execute(upd, approve(upd))
    assert again.status == R.DUPLICATE_SUPPRESSED and again.done and len(fake.writes("PATCH", "/deals/")) == patches


def test_a_replay_whose_read_back_no_longer_matches_is_reported_refuted_not_done(tmp_path):
    fake, clock, path = FakeHubSpot(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, _, mk1 = process(fake, path, clock)
    mk1(rep.bundle.tags).execute(upd, approve(upd))
    fake.deals["501"]["properties"]["redevops_payment_status"] = "someone-else"       # edited in HubSpot since
    _, _, _, _, mk2 = process(fake, path, clock)
    again = mk2(rep.bundle.tags).execute(upd, approve(upd))
    assert again.status == R.DUPLICATE_SUPPRESSED and not again.done and again.verification is VerificationState.REFUTED
    assert len(fake.writes("PATCH", "/deals/")) == 1


# ═══ (b) an UNCERTAIN prior outcome is never blindly repeated ═══════════════════════════════════════════
def test_a_lost_response_for_a_write_that_was_applied_is_recovered_by_read_back_not_resent(tmp_path):
    fake, clock, path = Flaky(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, j, mk = process(fake, path, clock)
    fake.arm("lost_response")
    out = mk(rep.bundle.tags).execute(task, approve(task))
    assert out.status == R.RECOVERED_VERIFIED and out.done and out.verification is VerificationState.VERIFIED
    assert out.receipt.status == "SUCCEEDED" and out.receipt.external_id == out.provider_object_id
    assert posts(fake) == 1 and len(fake.tasks) == 1
    assert j.get(task.idempotency_key).state == "verified"


def test_a_lost_response_for_a_write_that_never_arrived_is_not_resent_until_the_quiet_period_and_a_completed_lookup(tmp_path):
    fake, clock, path = Flaky(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, j, mk = process(fake, path, clock)
    fake.arm("lost_request")
    out = mk(rep.bundle.tags).execute(task, approve(task))
    assert out.status == R.OUTCOME_UNCERTAIN and not out.done and posts(fake) == 1 and not fake.tasks
    assert j.get(task.idempotency_key).state == "uncertain"
    # a restart right away: the completed lookup finds nothing, but a timed-out request may still land: refused, nothing sent
    clock.t += 5
    _, _, _, _, mk2 = process(fake, path, clock)
    soon = mk2(rep.bundle.tags).execute(task, approve(task))
    assert soon.status == R.REFUSED_UNRESOLVED and "not repeated" in soon.error and posts(fake) == 1
    # after the quiet period the same lookup is taken as proof it was not done, and ONE new attempt is made
    clock.t += 60
    _, _, _, j3, mk3 = process(fake, path, clock)
    later = mk3(rep.bundle.tags).execute(task, approve(task))
    assert later.status == R.EXECUTED_VERIFIED and posts(fake) == 2 and len(fake.tasks) == 1
    assert j3.get(task.idempotency_key).attempts == 2 and j3.get(task.idempotency_key).state == "verified"
    # and from then on it is a plain replay
    _, _, _, _, mk4 = process(fake, path, clock)
    assert mk4(rep.bundle.tags).execute(task, approve(task)).status == R.DUPLICATE_SUPPRESSED and posts(fake) == 2


def test_a_process_killed_after_the_write_was_applied_is_recovered_after_the_restart(tmp_path):
    fake, clock, path = Flaky(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, j, mk = process(fake, path, clock)
    fake.arm("crash_after")
    with pytest.raises(Crash):
        mk(rep.bundle.tags).execute(task, approve(task))
    assert posts(fake) == 1 and len(fake.tasks) == 1
    _, _, _, j2, mk2 = process(fake, path, clock)
    assert j2.get(task.idempotency_key).state == "sent"                          # the log knows it left and nothing came back
    out = mk2(rep.bundle.tags).execute(task, approve(task))
    assert out.status == R.RECOVERED_VERIFIED and out.done and posts(fake) == 1 and len(fake.tasks) == 1


def test_a_process_killed_before_the_request_arrived_is_not_resent_inside_the_quiet_period(tmp_path):
    fake, clock, path = Flaky(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, _, mk = process(fake, path, clock)
    fake.arm("crash_before")
    with pytest.raises(Crash):
        mk(rep.bundle.tags).execute(task, approve(task))
    assert not fake.tasks
    clock.t += 3
    _, _, _, _, mk2 = process(fake, path, clock)
    assert mk2(rep.bundle.tags).execute(task, approve(task)).status == R.REFUSED_UNRESOLVED and posts(fake) == 1
    clock.t += 120
    _, _, _, _, mk3 = process(fake, path, clock)
    assert mk3(rep.bundle.tags).execute(task, approve(task)).status == R.EXECUTED_VERIFIED and posts(fake) == 2 and len(fake.tasks) == 1


def test_an_open_write_that_cannot_be_looked_up_is_refused_until_a_person_resolves_it_with_evidence(tmp_path):
    fake, clock, path = Flaky(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, _, mk = process(fake, path, clock)
    fake.arm("crash_before")
    with pytest.raises(Crash):
        mk(rep.bundle.tags).execute(task, approve(task))
    clock.t += 300
    # HubSpot cannot answer the lookup (the association walk fails): not "absent", just unknown
    broken = Flaky()
    broken.tasks, broken.deals = fake.tasks, fake.deals
    real = broken.request
    broken.request = lambda m, u, **kw: (Response(500, json={"message": "down"}) if "/associations/" in u else real(m, u, **kw))
    _, _, _, j, mk2 = process(broken, path, clock)
    out = mk2(rep.bundle.tags).execute(task, approve(task))
    assert out.status == R.REFUSED_UNRESOLVED and not [c for c in broken.calls if c["method"] == "POST" and "/tasks" in c["url"]]
    key = task.idempotency_key
    for bad in (dict(actor="", reason="looked", evidence={"a": 1}), dict(actor="x@example.com", reason="", evidence={"a": 1}),
                dict(actor="x@example.com", reason="looked", evidence={})):
        with pytest.raises(ValueError):
            j.resolve(key, executed=False, **bad)                                  # a named person, a reason and evidence are all required
    j.resolve(key, executed=False, evidence={"checked": "task absent in HubSpot UI"}, actor="owner@example.com", reason="not created")
    assert j.get(key).state == "not_executed" and j.get(key).resolved_by == "owner@example.com"
    _, _, _, _, mk3 = process(fake, path, clock)
    assert mk3(rep.bundle.tags).execute(task, approve(task)).status == R.EXECUTED_VERIFIED


def test_an_uncertain_property_update_is_settled_by_comparing_the_deal(tmp_path):
    for mode, expect_status, expect_patches in (("lost_response", R.RECOVERED_VERIFIED, 1), ("lost_request", R.OUTCOME_UNCERTAIN, 1)):
        fake, clock, path = Flaky(), Clock(), tmp_path / f"{mode}.jsonl"
        rep, task, upd = proposals(fake)
        _, _, _, _, mk = process(fake, path, clock)
        fake.arm(mode)
        out = mk(rep.bundle.tags).execute(upd, approve(upd))
        assert out.status == expect_status and len(fake.writes("PATCH", "/deals/")) == expect_patches
    # applied -> the deal holds the intended values -> done. Not applied -> the proposal's own pre-write values are still there -> absent,
    # but inside the quiet period nothing is repeated; after it exactly one more PATCH
    clock.t += 90
    _, _, _, _, mk2 = process(fake, path, clock)
    assert mk2(rep.bundle.tags).execute(upd, approve(upd)).status == R.EXECUTED_VERIFIED and len(fake.writes("PATCH", "/deals/")) == 2


def test_a_property_update_that_someone_else_changed_is_ambiguous_and_refused(tmp_path):
    fake, clock, path = Flaky(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, _, mk = process(fake, path, clock)
    fake.arm("lost_request")
    mk(rep.bundle.tags).execute(upd, approve(upd))
    fake.deals["501"]["properties"]["redevops_payment_status"] = "changed-by-a-person"       # neither the intended value nor the pre-write one
    clock.t += 300
    _, _, _, _, mk2 = process(fake, path, clock)
    out = mk2(rep.bundle.tags).execute(upd, approve(upd))
    assert out.status == R.REFUSED_UNRESOLVED and len(fake.writes("PATCH", "/deals/")) == 1


def test_a_5xx_on_a_write_is_uncertain_but_a_4xx_is_a_plain_failure_that_may_be_retried(tmp_path):
    fake, clock, path = FakeHubSpot(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, j, mk = process(fake, path, clock)
    fake.inject = [Response(403, json={"status": "error", "message": "nope", "category": "MISSING_SCOPES"})]
    # the 403 is answered to the first call the executor makes that reaches the inject queue: the association walk of the task create is a read
    # that fails closed (nothing sent); use the PATCH path for a clean write-level refusal
    out = mk(rep.bundle.tags).execute(upd, approve(upd))
    assert out.status in (R.FAILED,) and j.get(upd.idempotency_key).state in ("failed", "planned")
    assert mk(rep.bundle.tags).execute(upd, approve(upd)).status == R.EXECUTED_VERIFIED       # a definite refusal does not block the retry
    fake2, path2 = FakeHubSpot(), tmp_path / "d2c2.jsonl"
    rep2, task2, upd2 = proposals(fake2)
    _, _, _, j2, mk2 = process(fake2, path2, clock)
    real = fake2.request
    sent = {"n": 0}

    def five_hundred(m, u, **kw):
        if m.upper() == "PATCH" and sent["n"] == 0:
            sent["n"] += 1
            real(m, u, **kw)                                                              # applied
            return Response(502, json={"message": "bad gateway"})
        return real(m, u, **kw)
    fake2.request = five_hundred
    out2 = mk2(rep2.bundle.tags).execute(upd2, approve(upd2))
    assert out2.status == R.RECOVERED_VERIFIED and len(fake2.writes("PATCH", "/deals/")) == 1


# ═══ (c) approval binding, read-back and receipts survive ═══════════════════════════════════════════════
def test_approval_is_checked_before_the_journal_on_every_path(tmp_path):
    fake, clock, path = FakeHubSpot(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, _, mk = process(fake, path, clock)
    assert mk(rep.bundle.tags).execute(upd, approve(upd)).status == R.EXECUTED_VERIFIED
    _, _, _, _, mk2 = process(fake, path, clock)
    ex = mk2(rep.bundle.tags)
    assert ex.execute(upd, None).status == R.REFUSED_NO_APPROVAL                         # a verified key is not a licence to replay without a person
    assert ex.execute(upd, R.Approval(upd.proposal_id, upd.content_digest(), "", "d")).status == R.REFUSED_NO_APPROVAL
    edited = D.WritebackProposal(upd.deal_ref, upd.kind, upd.category, {**upd.request, "properties": {"redevops_payment_status": "paid"}})
    assert ex.execute(edited, approve(upd)).status == R.REFUSED_NO_APPROVAL
    assert ex.execute(edited, approve(edited)).status != R.DUPLICATE_SUPPRESSED              # new content, new key, new approval: not a replay


def test_a_recovered_write_gets_a_receipt_from_a_separate_read_back(tmp_path):
    fake, clock, path = Flaky(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, _, mk = process(fake, path, clock)
    fake.arm("lost_response")
    n = len(fake.calls)
    out = mk(rep.bundle.tags).execute(task, approve(task))
    assert out.receipt is not None and out.receipt.decision_id == f"dec-{task.proposal_id}" and out.verification.is_success
    after = fake.calls[n:]
    write_idx = max(i for i, c in enumerate(after) if c["method"] == "POST" and c["url"].endswith("/crm/v3/objects/tasks"))
    assert any(c["method"] == "GET" and re.search(r"/tasks/\d+", c["url"]) for c in after[write_idx + 1:])   # a GET AFTER the write


def test_the_journal_is_hash_chained_holds_no_content_and_a_claim_is_won_by_exactly_one_process(tmp_path):
    fake, clock, path = FakeHubSpot(), Clock(), tmp_path / "d2c.jsonl"
    rep, task, upd = proposals(fake)
    _, _, _, j, mk = process(fake, path, clock)
    mk(rep.bundle.tags).execute(task, approve(task))
    mk(rep.bundle.tags).execute(upd, approve(upd))
    text = path.read_text()
    assert j.verify_chain() and "d2c.write.sent" in text and "d2c.write.readback" in text
    for fragment in (task.request["subject"], TOKEN, "Fabrikam", "@fabrikam.example"):
        assert fragment not in text                                                       # ids, digests, states: no subjects, names, tokens
    # two journal handles race to claim one new key: exactly one is told it holds it
    key = "rdo-race-0000"
    handles = [DealToCashJournal.at(str(tmp_path / "race.jsonl"), clock=clock) for _ in range(6)]
    won, barrier = [], threading.Barrier(len(handles))

    def go(h):
        barrier.wait()
        won.append(h.claim(key, proposal_id="p", capability="crm.task.create", provider="hubspot", kind="task", deal_ref="1",
                           content_digest="sha256:x", approver="a@example.com", decision_id="d"))
    ts = [threading.Thread(target=go, args=(h,)) for h in handles]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len([w for w in won if w]) == 1 and DealToCashJournal.at(str(tmp_path / "race.jsonl")).verify_chain()


def test_a_journal_that_cannot_be_written_stops_the_write_before_it_is_sent(tmp_path):
    fake, clock = FakeHubSpot(), Clock()
    rep, task, upd = proposals(fake)

    class Broken:
        def all(self):
            return []

        def append(self, *a, **k):
            raise OSError("disk full")

        def verify(self):
            return True
    res = InMemorySecretResolver()
    res.put("hubspot:token", {"access_token": TOKEN})
    adapter = HubSpotAdapter(transport=fake, resolver=res, credential_ref="hubspot:token", sleep=lambda s: None)
    reg = AdapterRegistry()
    reg.register(adapter)
    ctx = R.DataUseContext(DataUseGate(), customer_authorised=True)
    ex = R.DealToCashExecutor(reg, ctx, rep.bundle.tags, journal=DealToCashJournal(Broken(), clock=clock))
    out = ex.execute(upd, approve(upd))
    assert out.status == R.FAILED and "nothing was sent" in out.error and not fake.writes("PATCH", "/deals/")


def test_the_in_memory_default_still_never_repeats_an_uncertain_write():
    fake = Flaky()
    fk, adapter, reg, gate, ctx, source, _ = rig(fake)
    rep = run_investigate(source, gate)
    task = next(p for p in rep.proposals if p.kind == D.KIND_TASK and p.deal_ref == "502")
    ex = R.DealToCashExecutor(reg, ctx, rep.bundle.tags, allow_unverified=("crm.task.create",))
    fake.arm("lost_request")
    first = ex.execute(task, approve(task))
    again = ex.execute(task, approve(task))
    assert first.status == R.OUTCOME_UNCERTAIN and again.status == R.REFUSED_UNRESOLVED and posts(fake) == 1
