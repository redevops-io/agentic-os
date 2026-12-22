"""Workflow templates: a person launches one, every change waits for a person's approval as a governed write, happens once per business key and
is read back; refused, it changes nothing; launched twice, it proposes nothing again; a correction is approved by someone else."""
from __future__ import annotations

import datetime as dt
import json

import pytest

from agentic_os.governed_writes.actions import ACTIONS
from agentic_os.governed_writes.apps import OutcomeUnknown
from agentic_os.governed_writes.service import GovernedWrites, WriteError
from agentic_os.mission.principal import principal_of_signed_in
from agentic_os.user_context.store import UserContextStore
from agentic_os.workflows import TEMPLATES, WorkflowError, WorkflowRunner
from agentic_os.workflows.connections import Connections
from agentic_os.workflows.spec import stage_key
from tests._workflow_fakes import World

#: the deployment's operator launches (a requester credential never does: tests/test_workflow_routes_hosted.py); the tenant's approver decides
LAUNCHER, APPROVER, TENANT = "operator", "approver:acme", "acme"
AMBIENT = ("OPERATOR_BASIC_AUTH", "OUTREACH_BASIC_AUTH", "OPERATOR_BASIC_AUTH_USER", "OPERATOR_BASIC_AUTH_PASS", "AGENTIC_OS_CONTROL_TOKEN",
           "AGENTIC_OS_APPROVER_TOKENS", "AGENTIC_OS_TENANT_LIMITS", "AGENTIC_OS_PERMISSIONS", "CR_PERMISSIONS", "PERMISSIONS_KEY", "PERMISSIONS_DIR",
           "AGENTIC_OS_PEOPLE", "AGENTIC_OS_WORKFLOWS", "AGENTIC_OS_DEVELOPER_MODE")


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    for k in AMBIENT:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENTIC_OS_APPROVER_TOKENS", "acme=" + "A" * 40)
    monkeypatch.setenv("AGENTIC_OS_TENANT_LIMITS", json.dumps({"acme": {"policy_refs": ["app:*", "writes:decide"]}}))
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", str(tmp_path / "authority.db"))
    monkeypatch.setenv("AGENTIC_OS_REPLAY_DB", str(tmp_path / "replay.db"))
    monkeypatch.setenv("AGENTIC_OS_APPROVAL_SECRET", "s" * 48)


class FakeConnections(Connections):
    def __init__(self, world: World) -> None:
        super().__init__(world.writers(), lambda app: None)
        self.world, self.off = world, set()

    def client(self, app):
        return None if app in self.off else self.world.clients().get(app)


class Setup:
    def __init__(self, tmp_path, world=None, *, sub="a"):
        self.world = world or World()
        self.writes = GovernedWrites(tmp_path / sub / "writes", self.world.writers(), ttl_s=3600)
        self.context = UserContextStore(tmp_path / sub / "context")
        self.conns = FakeConnections(self.world)
        self.runner = WorkflowRunner(self.writes, self.conns, tmp_path / sub / "writes", tenant=TENANT, context_store=self.context,
                                     today=lambda: dt.date(2026, 12, 18))

    def launch(self, tid, subject, *, who=LAUNCHER, sample=False):
        p = self.runner.preview(tid, subject, person=who)
        return self.runner.launch(tid, subject, person=who, digest=p["digest"], sample=sample)

    def decide(self, run, *, approve=True, who=APPROVER, attested=False):
        stage = next(s for s in run["stages"] if s["state"] == "waiting_approval")
        shown = self.writes.get(stage["request_id"], tenant=TENANT, for_approver=True)
        self.writes.decide(stage["request_id"], approve=approve, digest=shown["digest"], approver=who, tenant=TENANT, attested=attested,
                           principal=principal_of_signed_in(who, TENANT, method="projects-sign-in"))
        return self.runner.run(run["run_id"])


# ── the definitions ──────────────────────────────────────────────────────────────
def test_every_write_step_declares_its_app_context_approval_business_key_and_read_back():
    assert set(TEMPLATES) == {"lead_followup", "invoice_recovery", "support_escalation", "payment_correction"}
    for t in TEMPLATES.values():
        writes = [s for s in t.spec.steps if s.kind == "write"]
        assert writes, t.spec.id
        for s in writes:
            assert s.app and s.stage and s.business_key and s.read_back and s.action in ACTIONS, (t.spec.id, s.id)
            assert ACTIONS[s.action].app == s.app
        declared = {k.key for k in t.context.keys}
        assert all(set(s.context) <= declared for s in t.spec.steps), t.spec.id
    assert TEMPLATES["payment_correction"].spec.steps[-1].separation_of_duties


def test_the_workflow_writes_reach_no_external_agent():
    from agentic_os.agent_gateway import app_record_capabilities
    names = {"support.request_outreach", "crm.request_note", "crm.request_task", "workflows.request_steps"}
    assert all(ACTIONS[n].served_by == "workflows" for n in names)
    assert not names & {m.name for m in app_record_capabilities.manifests()}


def test_templates_say_what_they_need_and_what_is_missing(tmp_path):
    s = Setup(tmp_path)
    s.conns.off = {"listmonk", "lago"}
    rows = {r["id"]: r for r in s.runner.templates()}
    assert rows["lead_followup"]["ready"] and rows["lead_followup"]["model"]["need"] == "none"
    s.conns.off = {"twenty"}
    rows = {r["id"]: r for r in s.runner.templates()}
    assert not rows["lead_followup"]["ready"] and "twenty" in rows["lead_followup"]["missing"]
    with pytest.raises(WorkflowError) as e:
        s.runner.candidates("lead_followup")
    assert e.value.code == "unavailable"


# ── 1. lead to follow-up ─────────────────────────────────────────────────────────
def test_lead_followup_end_to_end_with_refusal_approval_and_duplicate(tmp_path):
    s = Setup(tmp_path)
    w = s.world
    s.context.add({"kind": "preference", "level": "workflow", "ref": "acquisition.lead_followup", "key": "lead_followup.offer",
                   "value": "a 20-minute walkthrough"}, actor="user")
    assert {c["id"] for c in s.runner.candidates("lead_followup", sample=True)} == {w.dana, w.blocked, w.pat}   # never the real address
    blocked = s.runner.preview("lead_followup", w.blocked, person=LAUNCHER)
    assert not blocked["can_launch"] and "blocklisted" in blocked["blocked"][0]
    p = s.runner.preview("lead_followup", w.dana, person=LAUNCHER)
    assert "a 20-minute walkthrough" in p["draft"]["text"]
    assert any(u["key"] == "lead_followup.offer" and u["entry"] != "default" for u in p["context"])
    r = s.launch("lead_followup", w.dana, sample=True)
    assert r["state"] == "waiting_approval" and r["stages"][0]["approve_at"]
    assert w.cw.outgoing_to("dana.lead@example.invalid") == [] and w.tw.notes_of("person", w.dana) == []      # nothing before approval
    r = s.decide(r, approve=False)
    assert r["state"] == "stopped" and r["stages"][0]["state"] == "refused"
    assert w.cw.outgoing_to("dana.lead@example.invalid") == [] and w.tw.notes_of("person", w.dana) == []      # refused: nothing
    r = s.decide(s.launch("lead_followup", w.dana))                                                              # the key is free again
    assert r["state"] == "completed" and r["stages"][0]["result"]["state"] == "executed_verified"
    sent = w.cw.outgoing_to("dana.lead@example.invalid")
    assert [m["content"] for m in sent] == [p["draft"]["text"]]
    notes = w.tw.notes_of("person", w.dana)
    key = stage_key("lead_followup", "follow_up", ["lead_followup", w.dana])
    assert len(notes) == 1 and f"[{key}]" in notes[0]["bodyV2"]["markdown"]
    assert {l["app"] for l in r["stages"][0]["links"]} == {"chatwoot", "twenty"}
    with pytest.raises(WorkflowError) as e:
        s.launch("lead_followup", w.dana)
    assert e.value.code == "duplicate"
    assert len(w.cw.outgoing_to("dana.lead@example.invalid")) == 1


def test_with_every_local_record_lost_the_business_key_in_the_apps_still_stops_a_second_send(tmp_path, monkeypatch):
    w = World()
    first = Setup(tmp_path, w, sub="first")
    first.decide(first.launch("lead_followup", w.dana))
    first.decide(first.launch("invoice_recovery", f"erpnext:{w.invoice}"))
    first.decide(first.launch("support_escalation", str(w.urgent)), attested=False)
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", str(tmp_path / "authority-new.db"))           # the ledger and the runs are gone
    again = Setup(tmp_path, w, sub="second")
    out = len(w.cw.outgoing_to("dana.lead@example.invalid")), len(w.cw.outgoing_to("billing@harbor.invalid"))
    comments, notes = len(w.erp.comments("Sales Invoice", w.invoice)), len(w.tw.notes_of("person", w.dana))
    for tid, subject in (("lead_followup", w.dana), ("invoice_recovery", f"erpnext:{w.invoice}")):
        r = again.decide(again.launch(tid, subject))
        assert r["state"] == "completed" and r["stages"][0]["result"]["state"] == "no_change", r["stages"][0]["result"]
    assert (len(w.cw.outgoing_to("dana.lead@example.invalid")), len(w.cw.outgoing_to("billing@harbor.invalid"))) == out
    assert len(w.erp.comments("Sales Invoice", w.invoice)) == comments and len(w.tw.notes_of("person", w.dana)) == notes
    p = again.runner.preview("support_escalation", str(w.urgent), person=LAUNCHER)
    assert not p["can_launch"] and "already escalated" in p["blocked"][0]


def test_the_plan_is_recomputed_at_launch_and_must_be_what_was_shown(tmp_path):
    s = Setup(tmp_path)
    p = s.runner.preview("lead_followup", s.world.dana, person=LAUNCHER)
    s.context.add({"kind": "preference", "level": "workflow", "ref": "acquisition.lead_followup", "key": "lead_followup.offer",
                   "value": "a site visit"}, actor="user")
    with pytest.raises(WorkflowError) as e:
        s.runner.launch("lead_followup", s.world.dana, person=LAUNCHER, digest=p["digest"])
    assert e.value.code == "conflict"
    assert s.writes.list(tenant=TENANT) == []


def test_run_with_sample_data_never_touches_a_real_address(tmp_path):
    s = Setup(tmp_path)
    with pytest.raises(WorkflowError) as e:
        s.launch("lead_followup", s.world.real, sample=True)
    assert e.value.code == "refused"
    assert s.writes.list(tenant=TENANT) == []


def test_without_authority_records_nothing_is_launched(tmp_path):
    s = Setup(tmp_path)

    class NoGuard(WorkflowRunner):
        guard = None
    r = NoGuard(s.writes, s.conns, tmp_path / "x", tenant=TENANT)
    p = r.preview("lead_followup", s.world.dana, person=LAUNCHER)
    assert not p["can_launch"] and p["blocked"]
    with pytest.raises(WorkflowError) as e:
        r.launch("lead_followup", s.world.dana, person=LAUNCHER, digest=p["digest"])
    assert e.value.code == "unavailable" and s.writes.list(tenant=TENANT) == []


def test_an_unknown_outcome_is_held_and_never_repeated(tmp_path):
    s = Setup(tmp_path)
    w = s.world
    w.cw.fail["send_message"] = OutcomeUnknown("the answer did not come back")
    r = s.decide(s.launch("lead_followup", w.dana))
    assert r["state"] == "needs_attention" and r["stages"][0]["state"] == "outcome_unknown"
    assert w.tw.notes_of("person", w.dana) == []                                                    # the later step was not attempted
    w.cw.fail.clear()
    assert not s.runner.preview("lead_followup", w.dana, person=LAUNCHER)["can_launch"]
    with pytest.raises(WorkflowError) as e:
        s.launch("lead_followup", w.dana)
    assert e.value.code == "duplicate"


def test_a_step_failing_after_an_earlier_one_changed_something_says_so_and_stops(tmp_path):
    s = Setup(tmp_path)
    w = s.world
    w.tw.fail["create_note"] = RuntimeError("down")
    r = s.decide(s.launch("lead_followup", w.dana))
    res = r["stages"][0]["result"]
    assert r["state"] == "completed_with_problems" and res["state"] == "executed_unverified"
    assert "step 2 (crm.request_note)" in res["note"]
    assert len(w.cw.outgoing_to("dana.lead@example.invalid")) == 1
    with pytest.raises(WorkflowError):                                                              # and it is not sent again
        s.launch("lead_followup", w.dana)


def test_cancelling_revokes_the_runs_authority_so_its_request_cannot_run(tmp_path):
    s = Setup(tmp_path)
    w = s.world
    r = s.launch("lead_followup", w.dana)
    stage = r["stages"][0]
    shown = s.writes.get(stage["request_id"], tenant=TENANT, for_approver=True)
    cancelled = s.runner.cancel(r["run_id"], person=LAUNCHER)
    assert cancelled["state"] == "cancelled" and cancelled["stages"][0]["state"] == "cancelled"
    # the waiting request is withdrawn, not left for someone to approve: it is gone from what waits, and deciding it is refused
    gone = s.writes.get(stage["request_id"], tenant=TENANT)
    assert gone["state"] == "withdrawn" and "cancelled the workflow run" in gone["note"]
    assert s.writes.list(tenant=TENANT, state="pending") == []
    with pytest.raises(WriteError) as e:
        s.writes.decide(stage["request_id"], approve=True, digest=shown["digest"], approver=APPROVER, tenant=TENANT,
                        principal=principal_of_signed_in(APPROVER, TENANT, method="projects-sign-in"))
    assert e.value.code == "conflict"
    assert w.cw.outgoing_to("dana.lead@example.invalid") == [] and w.tw.notes_of("person", w.dana) == []
    assert s.runner.run(r["run_id"])["state"] == "cancelled"
    assert s.decide(s.launch("lead_followup", w.dana))["state"] == "completed"      # nothing was written: the business key is free again


# ── 2. overdue invoice recovery ──────────────────────────────────────────────────
def test_invoice_recovery_sends_once_and_comments_on_the_invoice(tmp_path):
    s = Setup(tmp_path)
    w = s.world
    ids = {c["id"] for c in s.runner.candidates("invoice_recovery", sample=True)}
    assert f"erpnext:{w.invoice}" in ids and "lago:l-1" in ids
    p = s.runner.preview("invoice_recovery", f"erpnext:{w.invoice}", person=LAUNCHER)
    assert {f["app"] for f in p["facts"]} >= {"erpnext", "twenty", "chatwoot"}
    assert [x["action"] for x in p["stages"][0]["inputs"]["steps"]] == ["support.request_outreach", "erp.request_comment"]
    before = len(w.cw.outgoing_to("billing@harbor.invalid"))
    r = s.launch("invoice_recovery", f"erpnext:{w.invoice}")
    assert len(w.cw.outgoing_to("billing@harbor.invalid")) == before and w.erp.comments("Sales Invoice", w.invoice) == []
    r = s.decide(r)
    assert r["state"] == "completed"
    assert len(w.cw.outgoing_to("billing@harbor.invalid")) == before + 1
    assert len(w.erp.comments("Sales Invoice", w.invoice)) == 1
    lago = s.runner.preview("invoice_recovery", "lago:l-1", person=LAUNCHER)
    steps = lago["stages"][0]["inputs"]["steps"]
    assert steps[1]["inputs"]["doctype"] == "Customer" and steps[1]["inputs"]["name"] == "Harbor Supplies"


def test_context_constraints_narrow_what_is_offered(tmp_path):
    s = Setup(tmp_path)
    s.context.add({"kind": "rule", "level": "workflow", "ref": "finance.invoice_recovery", "key": "invoice_reminder.min_amount",
                   "value": 5000}, actor="user")
    assert not any(c["id"].startswith("erpnext:") for c in s.runner.candidates("invoice_recovery"))


# ── 3. support escalation ────────────────────────────────────────────────────────
def test_support_escalation_writes_a_private_note_a_task_and_only_a_draft_order(tmp_path):
    s = Setup(tmp_path)
    w = s.world
    s.context.add({"kind": "preference", "level": "workflow", "ref": "operations.support_escalation", "key": "escalation.supplier",
                   "value": "Quartz Tooling"}, actor="user")
    assert str(w.urgent) in {c["id"] for c in s.runner.candidates("support_escalation", sample=True)}
    p = s.runner.preview("support_escalation", str(w.urgent), person=LAUNCHER)
    assert [x["action"] for x in p["stages"][0]["inputs"]["steps"]] == [
        "support.request_private_note", "crm.request_task", "erp.request_draft_purchase_order"]
    r = s.launch("support_escalation", str(w.urgent))
    assert w.cw.private_in(w.urgent) == [] and w.tw.tasks_of("person", w.pat) == []
    r = s.decide(r)
    assert r["state"] == "completed"
    assert len(w.cw.private_in(w.urgent)) == 1 and w.cw.outgoing_to("pat@northwind.invalid") == []   # the customer is sent nothing
    assert len(w.tw.tasks_of("person", w.pat)) == 1 and len(w.tw.tasks_of("company", w.northwind)) == 1
    pos = [d for (t, _), d in w.erp.docs.items() if t == "Purchase Order"]
    assert len(pos) == 1 and pos[0]["docstatus"] == 0 and pos[0]["supplier"] == "Quartz Tooling"


def test_escalation_without_a_supplier_proposes_no_order(tmp_path):
    s = Setup(tmp_path)
    p = s.runner.preview("support_escalation", str(s.world.urgent), person=LAUNCHER)
    assert "erp.request_draft_purchase_order" not in [x["action"] for x in p["stages"][0]["inputs"]["steps"]]
    assert any("escalation.supplier" in n for n in p["notes"])


# ── separation of duties: the real correction, through the hosted app, is in tests/test_workflow_routes_hosted.py ──
def test_a_named_proposer_is_part_of_what_is_approved_and_is_never_covered_by_a_preauthorization(tmp_path, monkeypatch):
    """A preauthorization that DOES cover the agent and the action: the plain request runs under it at once; the same change proposed on behalf
    of a person waits for another person."""
    from agentic_os.agent_gateway.agent_tokens import record_authority
    from agentic_os.governed_writes import preauthorization as P
    import os
    import time
    monkeypatch.setenv(P.ENV_ENABLED, "1")
    monkeypatch.setenv("AGENTIC_OS_TENANT_LIMITS", json.dumps({"acme": {"policy_refs": ["app:*", "writes:decide", "writes:preauthorize"]}}))
    w = World()
    writes = GovernedWrites(tmp_path / "w", w.writers(), ttl_s=3600)
    now = time.time()
    record_authority(os.environ["AGENTIC_OS_AUTHORITY_DB"], "a1", ["erp.propose"], tenant=TENANT, issued_at=now, expires_at=now + 3600)
    grant = writes.preauthorize(tenant=TENANT, requester="agent:a1", actions=["erp.request_comment"], max_uses=5, minutes=60,
                                created_by=APPROVER, reason="the follow-up flow")
    assert grant["state"] == "active"
    args = {"doctype": "Sales Invoice", "name": w.invoice, "text": "x"}
    plain = writes.request(tenant=TENANT, requester="agent:a1", action="erp.request_comment", inputs=args, idempotency_key="k-1")
    named = writes.request(tenant=TENANT, requester="agent:a1", action="erp.request_comment", inputs=args, idempotency_key="k-2",
                           on_behalf_of=LAUNCHER)
    a = writes.get(plain["request_id"], tenant=TENANT, for_approver=True)
    b = writes.get(named["request_id"], tenant=TENANT, for_approver=True)
    assert a["state"] == "executed_verified" and grant["id"] in a["decided_by"]          # the preauthorization applies to the plain one
    assert b["state"] == "pending" and b["decided_by"] == ""                              # and never to one a person proposed
    other = writes.request(tenant=TENANT, requester="agent:a1", action="erp.request_comment", inputs=args, idempotency_key="k-3",
                           on_behalf_of="someone else")
    assert a["proposed_by"] == "" and b["proposed_by"] == LAUNCHER
    assert writes.get(other["request_id"], tenant=TENANT, for_approver=True)["digest"] != b["digest"]   # who proposed it is approved too
    assert writes.preauthorizations.get(grant["id"])["uses"] == 1
    assert len(w.erp.comments("Sales Invoice", w.invoice)) == 1


# ── review of 1932d0cd: regressions (each failed on that commit) ─────────────────
def test_R4_a_lost_note_and_lost_records_never_send_the_message_twice(tmp_path, monkeypatch):
    """The business key is recorded in the conversation BEFORE the message: a note that cannot be written stops the send, so with every local
    record lost a second run sends exactly once."""
    w = World()
    first = Setup(tmp_path, w, sub="first")
    w.cw.fail["add_private_note"] = RuntimeError("boom")
    r = first.decide(first.launch("lead_followup", w.dana))
    assert r["stages"][0]["result"]["state"] in ("executed_unverified", "outcome_unknown")
    assert w.cw.outgoing_to("dana.lead@example.invalid") == []                       # nothing went out without its key
    w.cw.fail.clear()
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", str(tmp_path / "authority-new.db"))
    again = Setup(tmp_path, w, sub="second")
    again.decide(again.launch("lead_followup", w.dana))
    assert len(w.cw.outgoing_to("dana.lead@example.invalid")) == 1
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", str(tmp_path / "authority-third.db"))
    third = Setup(tmp_path, w, sub="third")
    r = third.decide(third.launch("lead_followup", w.dana))
    assert r["stages"][0]["result"]["state"] == "no_change" and len(w.cw.outgoing_to("dana.lead@example.invalid")) == 1


def test_a_reservation_with_no_message_after_it_is_never_sent_by_itself(tmp_path, monkeypatch):
    """The process stops between the key and the message (here: the send's answer is lost and the message did not arrive), and the local
    records are lost: the next run does not send, it asks for a check (outcome unknown, held)."""
    w = World()
    first = Setup(tmp_path, w, sub="first")
    w.cw.fail["send_message"] = OutcomeUnknown("no answer")
    assert first.decide(first.launch("lead_followup", w.dana))["state"] == "needs_attention"
    w.cw.fail.clear()
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", str(tmp_path / "authority-new.db"))
    again = Setup(tmp_path, w, sub="second")
    r = again.decide(again.launch("lead_followup", w.dana))
    assert r["state"] == "needs_attention" and r["stages"][0]["result"]["state"] == "outcome_unknown"
    assert "earlier attempt did not finish" in r["stages"][0]["result"]["note"]
    assert w.cw.outgoing_to("dana.lead@example.invalid") == [] and w.tw.notes_of("person", w.dana) == []


def test_the_key_is_found_beyond_the_first_page_of_messages(tmp_path, monkeypatch):
    w = World()
    first = Setup(tmp_path, w, sub="first")
    first.decide(first.launch("lead_followup", w.dana))
    conv = next(c["id"] for c in w.cw.convs.values() if w.cw.contacts[c["contact_id"]]["email"] == "dana.lead@example.invalid")
    for n in range(3 * w.cw.PAGE):                                                    # the customer and the team keep writing
        w.cw.msgs[conv].append({"id": w.cw._next(), "content": f"later {n}", "private": n % 2 == 0, "message_type": n % 2})
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", str(tmp_path / "authority-new.db"))
    again = Setup(tmp_path, w, sub="second")
    r = again.decide(again.launch("lead_followup", w.dana))
    assert r["stages"][0]["result"]["state"] == "no_change" and len(w.cw.outgoing_to("dana.lead@example.invalid")) == 1 + 3 * w.cw.PAGE // 2


def test_R5_a_note_someone_else_wrote_cannot_pass_for_the_business_key(tmp_path):
    """The key is a MAC only this installation can make: the unkeyed digest of 1932d0cd, placed in the conversation beforehand, stops nothing,
    the message is sent and read back, and the CRM note says what really happened."""
    from agentic_os.agent_gateway.business_keys import business_digest
    s = Setup(tmp_path)
    w = s.world
    forged = "wf-" + business_digest("workflow:lead_followup.follow_up", {"subject": ["lead_followup", w.dana]}, ("subject",))[3:19]
    assert forged != stage_key("lead_followup", "follow_up", ["lead_followup", w.dana])
    conv = w.cw.add_conversation(w.cw.add_contact("Dana", "dana.lead@example.invalid"))
    w.cw.add_private_note(conv, f"internal [{forged}]")
    r = s.decide(s.launch("lead_followup", w.dana))
    res = r["stages"][0]["result"]
    assert r["state"] == "completed" and res["state"] == "executed_verified" and "nothing was sent again" not in (res["note"] or "")
    assert len(w.cw.outgoing_to("dana.lead@example.invalid")) == 1
    assert [n["title"] for n in w.tw.notes_of("person", w.dana)] == ["Follow-up sent"]


def test_a_key_that_does_not_verify_is_not_written(tmp_path):
    """A request whose key was not made for its stage and record (changed in the stored plan, or by hand) writes nothing."""
    s = Setup(tmp_path)
    w = s.world
    p = s.runner.preview("lead_followup", w.dana, person=LAUNCHER)
    inputs = json.loads(json.dumps(p["stages"][0]["inputs"]))
    assert inputs["stage"] == "follow_up" and inputs["subject"] == ["lead_followup", w.dana]
    other = stage_key("lead_followup", "follow_up", ["lead_followup", w.blocked])         # a real key, of another record
    for step in inputs["steps"]:
        step["inputs"]["key"] = other
    from agentic_os.governed_writes.apps import NotApplied
    from agentic_os.governed_writes.workflow_actions import check_steps
    with pytest.raises(NotApplied) as e:
        check_steps(inputs, tenant=TENANT, writers=w.writers())
    assert "business key" in str(e.value)
    with pytest.raises(WriteError):
        s.writes.request(tenant=TENANT, requester="agent:workflow-forged", action="workflows.request_steps", inputs=inputs, idempotency_key="f-1")
    assert w.cw.outgoing_to("dana.lead@example.invalid") == []


def test_without_an_installation_secret_nothing_is_planned(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTIC_OS_APPROVAL_SECRET", raising=False)
    s = Setup(tmp_path)
    with pytest.raises(WorkflowError) as e:
        s.runner.preview("lead_followup", s.world.dana, person=LAUNCHER)
    assert e.value.code == "unavailable" and "approval secret" in e.value.detail


def test_m2_a_revocation_that_fails_does_not_cancel_and_says_so(tmp_path, monkeypatch):
    s = Setup(tmp_path)
    r = s.launch("lead_followup", s.world.dana)

    def broken(*a, **k):
        raise OSError("read-only")
    monkeypatch.setattr(s.runner.guard.envelopes, "revoke", broken)
    with pytest.raises(WorkflowError) as e:
        s.runner.cancel(r["run_id"], person=LAUNCHER)
    assert e.value.code == "unavailable" and "not cancelled" in e.value.detail
    assert s.runner.run(r["run_id"])["state"] == "waiting_approval"
    assert s.writes.get(r["stages"][0]["request_id"], tenant=TENANT)["state"] == "pending"     # still there to refuse by hand


def test_m4_reading_a_run_changes_nothing(tmp_path):
    """GET /runs and /runs/{id} only read. Following (proposing the next stage, settling business keys) happens on a person's POST (refresh,
    launch, cancel) or right after a decision."""
    s = Setup(tmp_path)
    r = s.launch("lead_followup", s.world.dana)
    rid = r["stages"][0]["request_id"]
    s.writes.listeners.clear()                                                        # no follow-up after the decision, for this test
    shown = s.writes.get(rid, tenant=TENANT, for_approver=True)
    s.writes.decide(rid, approve=False, digest=shown["digest"], approver=APPROVER, tenant=TENANT,
                    principal=principal_of_signed_in(APPROVER, TENANT, method="projects-sign-in"))
    assert s.runner.run(r["run_id"])["state"] == "waiting_approval"                 # read: as recorded
    assert [x["state"] for x in s.runner.runs()] == ["waiting_approval"]
    assert s.runner.refresh(r["run_id"])["state"] == "stopped"                       # followed: what the decision did


def test_m3_the_approval_card_shows_the_address_and_every_order_line(tmp_path):
    from agentic_os.projects.approval_center import ApprovalCenter, Person
    s = Setup(tmp_path)
    w = s.world
    s.context.add({"kind": "preference", "level": "workflow", "ref": "operations.support_escalation", "key": "escalation.supplier",
                   "value": "Quartz Tooling"}, actor="user")
    lead = s.launch("lead_followup", w.dana)
    esc = s.launch("support_escalation", str(w.urgent))
    center = ApprovalCenter(writes=s.writes)
    card = dict(center.card(Person(APPROVER), "writes", lead["stages"][0]["request_id"]).changes)
    assert "<dana.lead@example.invalid>" in card["Change 1 of 2 (chatwoot)"]
    card = dict(center.card(Person(APPROVER), "writes", esc["stages"][0]["request_id"]).changes)
    assert card["Change 3 of 3 (erpnext)"].endswith("GASKET × 40")


def test_m5_a_chatwoot_account_that_is_not_a_number_is_not_a_connection():
    from agentic_os.governed_writes.apps import writer_from_fields
    base = {"base_url": "https://support.example.invalid", "api_token": "t" * 20}
    assert writer_from_fields("chatwoot", {**base, "account_id": "7"}).account_id == "7"
    for bad in ("", "abc", "7a", "-1", "0", "٣"):
        assert writer_from_fields("chatwoot", {**base, "account_id": bad}) is None, bad
    assert writer_from_fields("chatwoot", base) is None                               # never account 1 by default


def test_N2_a_chatwoot_connection_without_its_account_is_said_to_be_one_for_reads_and_writes(tmp_path):
    """A connection saved before the account id was required: the dashboards' reader, the workflows and their links refuse it with words
    the person can act on, and never read, write or link account 1."""
    import types
    from agentic_os.app_connections import CHATWOOT_NO_ACCOUNT, AppConnections, ConnectionProblem, chatwoot_account
    from agentic_os.dashboards import sources as S
    from agentic_os.workflows.connections import link
    old = {"base_url": "https://support.example.invalid", "api_token": "t" * 20, "account_id": ""}
    conns = AppConnections.__new__(AppConnections)
    conns.has, conns.fields = (lambda app: app == "chatwoot"), (lambda app: dict(old))
    with pytest.raises(ConnectionProblem) as e:
        conns.dashboard_client("chatwoot")
    assert "account id" in str(e.value)
    conns.fields = lambda app: {**old, "account_id": "7"}
    assert conns.dashboard_client("chatwoot").account_id == "7"
    ctx = types.SimpleNamespace(clients={}, connected_client=lambda sid: (_ for _ in ()).throw(ConnectionProblem(CHATWOOT_NO_ACCOUNT)))
    client, status = S._client(ctx, "chatwoot", lambda: (_ for _ in ()).throw(AssertionError("the environment is not read")), "x")
    assert client is None and status.state == S.UNAVAILABLE and "account id" in status.detail
    assert [chatwoot_account({"account_id": v}) for v in ("7", " 7 ", "", "0", "1a", None)] == ["7", "7", "", "", "", ""]
    assert link("https://support.example.invalid", "chatwoot", "", 5, {"account_id": ""}) == ""
    assert link("https://support.example.invalid", "chatwoot", "", 5, {"account_id": "7"}).endswith("/accounts/7/conversations/5")
    w = World()
    writers = {k: v for k, v in w.writers().items() if k != "chatwoot"}
    fields = {"chatwoot": old}
    s = Setup(tmp_path)
    s.runner.connections = Connections(writers, lambda app: fields.get(app))
    rows = {r["id"]: r for r in s.runner.templates()}
    assert rows["lead_followup"]["ready"] is False and rows["lead_followup"]["problems"] == [CHATWOOT_NO_ACCOUNT]
    with pytest.raises(WorkflowError) as e:
        s.runner.candidates("lead_followup", sample=True)
    assert e.value.code == "unavailable" and "account id" in e.value.detail


def test_N1_a_request_whose_proposer_was_nobody_known_is_never_approved(tmp_path, monkeypatch):
    """The people mapping could not be used when the change was proposed: the request recorded nobody, and it is refused even once the
    mapping is fixed (fail closed: propose it again)."""
    from agentic_os.agent_gateway.agent_tokens import record_authority
    from agentic_os.governed_writes import people
    import os
    import time
    w = World()
    writes = GovernedWrites(tmp_path / "w", w.writers(), ttl_s=3600)
    now = time.time()
    record_authority(os.environ["AGENTIC_OS_AUTHORITY_DB"], "a1", ["erp.propose"], tenant=TENANT, issued_at=now, expires_at=now + 3600)
    monkeypatch.setenv(people.ENV, "not json")
    req = writes.request(tenant=TENANT, requester="agent:a1", action="erp.request_comment", idempotency_key="k-1",
                         inputs={"doctype": "Sales Invoice", "name": w.invoice, "text": "x"}, on_behalf_of=LAUNCHER)
    monkeypatch.setenv(people.ENV, json.dumps({"robin": [LAUNCHER], "sam": [APPROVER]}))
    shown = writes.get(req["request_id"], tenant=TENANT, for_approver=True)
    with pytest.raises(WriteError) as e:
        writes.decide(req["request_id"], approve=True, digest=shown["digest"], approver=APPROVER, tenant=TENANT,
                      principal=principal_of_signed_in(APPROVER, TENANT, method="projects-sign-in"))
    assert e.value.code == "refused" and "propose it again" in str(e.value)
    assert w.erp.comments("Sales Invoice", w.invoice) == []
    req2 = writes.request(tenant=TENANT, requester="agent:a1", action="erp.request_comment", idempotency_key="k-2",
                          inputs={"doctype": "Sales Invoice", "name": w.invoice, "text": "y"}, on_behalf_of=LAUNCHER)
    shown = writes.get(req2["request_id"], tenant=TENANT, for_approver=True)
    out = writes.decide(req2["request_id"], approve=True, digest=shown["digest"], approver=APPROVER, tenant=TENANT,
                        principal=principal_of_signed_in(APPROVER, TENANT, method="projects-sign-in"))
    assert out["state"] == "executed_verified"                                       # proposed again, with people known: another person approves


def test_F1_a_persons_unusable_chatwoot_connection_never_falls_back_to_the_deployments(tmp_path):
    """The deployment configured its own Chatwoot (environment), and the person connected theirs without an account id: the workflows and the
    governed writes say the person's connection needs its account id, and neither reads from nor writes to the deployment's Chatwoot instead."""
    import types
    from agentic_os.app_connections import CHATWOOT_NO_ACCOUNT
    from agentic_os.governed_writes.apps import ConnectedWriters
    w = World()
    static = w.writers()                                                              # includes the deployment's Chatwoot
    assert static.get("chatwoot") is not None
    broken = {"chatwoot": {"base_url": "https://support.example.invalid", "api_token": "t" * 20, "account_id": ""}}
    conns = types.SimpleNamespace(has=lambda app: app in broken, fields=lambda app: dict(broken[app]))
    writers = ConnectedWriters(static, lambda: conns)
    assert writers.get("chatwoot") is None and writers.get("erpnext") is static["erpnext"]
    s = Setup(tmp_path)
    s.runner.connections = Connections(static, lambda app: broken.get(app))
    assert s.runner.connections.client("chatwoot") is None
    rows = {r["id"]: r for r in s.runner.templates()}
    assert rows["lead_followup"]["ready"] is False and rows["lead_followup"]["problems"] == [CHATWOOT_NO_ACCOUNT]
    with pytest.raises(WorkflowError) as e:
        s.runner.candidates("lead_followup", sample=True)
    assert "account id" in e.value.detail
    assert w.cw.outgoing_to("dana.lead@example.invalid") == []


def test_N3_the_lookups_made_from_the_governed_writes_never_wait_for_a_run(tmp_path):
    """launcher_of (the footer) and on_decided run on the governed writes' threads: they use their own connection and lock, so a run that holds
    the runner's lock while it proposes a write cannot deadlock with them."""
    import threading
    s = Setup(tmp_path)
    run = s.launch("lead_followup", s.world.dana)
    out = {}
    with s.runner._lock:                                                              # a run is busy (another thread, in real life)
        t = threading.Thread(target=lambda: out.update(who=s.runner.launcher_of("agent:workflow-" + run["run_id"])))
        t.start()
        t.join(5)
    assert not t.is_alive() and out["who"] == LAUNCHER


def test_m6_no_agent_is_issued_or_given_authority_as_a_workflow_run(tmp_path):
    from agentic_os.agent_gateway import agent_tokens as AT
    with pytest.raises(ValueError):
        AT.issue(str(tmp_path / "agents.json"), "workflow-wr_0123456789abcdef", ["crm.records.read"], minutes=5)
    with pytest.raises(ValueError):
        AT.record_authority(str(tmp_path / "a.db"), "workflow-wr_1", ["crm.records.read"], tenant=TENANT, issued_at=0, expires_at=60)
    assert AT.issue(str(tmp_path / "agents.json"), "flow-helper", ["crm.records.read"], minutes=5)


def test_m7_what_a_person_launched_says_so_in_the_application(tmp_path):
    s = Setup(tmp_path)
    w = s.world
    s.decide(s.launch("invoice_recovery", f"erpnext:{w.invoice}"))
    comment = w.erp.comments("Sales Invoice", w.invoice)[0]["content"]
    assert f"Launched by {LAUNCHER} through a workflow and approved by {APPROVER}" in comment
    assert "external agent" not in comment


def test_messages_to_customers_can_be_turned_off(tmp_path, monkeypatch):
    s = Setup(tmp_path)
    r = s.launch("lead_followup", s.world.dana)                                       # proposed while sending was on
    monkeypatch.setenv("AGENTIC_OS_WORKFLOWS", "no-messages")
    rows = {t["id"]: t for t in s.runner.templates()}
    assert not rows["lead_followup"]["ready"] and not rows["invoice_recovery"]["ready"] and rows["support_escalation"]["ready"]
    p = s.runner.preview("invoice_recovery", f"erpnext:{s.world.invoice}", person=LAUNCHER)
    assert not p["can_launch"] and any("turned off" in b for b in p["blocked"])
    r = s.decide(r)                                                                   # approved after it was turned off: nothing is sent
    assert r["stages"][0]["result"]["state"] == "failed" and s.world.cw.outgoing_to("dana.lead@example.invalid") == []
    monkeypatch.setenv("AGENTIC_OS_WORKFLOWS", "sometimes")                            # not a setting: off
    from agentic_os.governed_writes.workflow_actions import setting
    assert setting() == "off"


def test_twenty_and_chatwoot_are_read_to_the_last_page():
    import httpx
    from agentic_os.governed_writes.apps import ChatwootWriter, TwentyWriter
    from agentic_os.governed_writes.workflow_actions import every_message
    calls = []

    def twenty(request):
        calls.append(dict(request.url.params))
        after = request.url.params.get("starting_after")
        page = {None: (["n1", "n2"], True, "c1"), "c1": (["n3"], True, "c2"), "c2": (["n4"], False, "c3")}[after]
        return httpx.Response(200, json={"data": {"noteTargets": [{"note": {"id": i}} for i in page[0]]},
                                         "pageInfo": {"hasNextPage": page[1], "endCursor": page[2]}})
    tw = TwentyWriter("https://crm.example.invalid", "k" * 20, shadow=False, transport=httpx.MockTransport(twenty))
    assert [n["id"] for n in tw.notes_of("person", "d0000000-0000-0000-0000-000000000001")] == ["n1", "n2", "n3", "n4"]
    assert [c.get("starting_after") for c in calls] == [None, "c1", "c2"]
    msgs = [{"id": i, "content": f"m{i}", "private": False, "message_type": 0} for i in range(1, 46)]

    def chatwoot(request):
        before = request.url.params.get("before")
        rows = [m for m in msgs if before is None or m["id"] < int(before)][-20:]
        return httpx.Response(200, json={"meta": {}, "payload": rows})
    cw = ChatwootWriter("https://support.example.invalid", "t" * 20, "3", transport=httpx.MockTransport(chatwoot))
    assert [m["id"] for m in every_message(cw, 9)] == list(range(1, 46))


# ── the apps a person connects ───────────────────────────────────────────────────
def test_connected_writers_follow_the_apps_a_person_connects(monkeypatch):
    from agentic_os.governed_writes.apps import ConnectedWriters, TwentyWriter
    monkeypatch.delenv("TWENTY_WRITE_SHADOW_MODE", raising=False)

    class Conns:
        def __init__(self):
            self.f, self.listeners = {}, []

        def has(self, app):
            return app in self.f

        def fields(self, app):
            return self.f[app]

        def add_listener(self, fn):
            self.listeners.append(fn)

    conns = Conns()
    live = ConnectedWriters({"apps": object()}, lambda: conns)
    assert "twenty" not in live and "workflows" not in live and "apps" in live
    conns.f["twenty"] = {"base_url": "https://crm.example.invalid", "api_key": "k" * 20}
    for fn in conns.listeners:
        fn()
    assert isinstance(live["twenty"], TwentyWriter) and live["twenty"].shadow is False and "workflows" in live
    del conns.f["twenty"]
    for fn in conns.listeners:
        fn()
    assert "twenty" not in live


# ── the installed app ────────────────────────────────────────────────────────────
def test_the_desktop_app_serves_workflows_to_its_person_only_and_lists_their_context(tmp_path, monkeypatch):
    from tests._desktop_world import DesktopWorld
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    rows = w.get("/api/workflows/templates").json()["templates"]
    assert {r["id"] for r in rows} == set(TEMPLATES) and not any(r["ready"] for r in rows)     # nothing is connected yet
    from fastapi.testclient import TestClient
    stranger = TestClient(w.app, base_url=str(w.client.base_url), raise_server_exceptions=False)
    assert stranger.get("/api/workflows/templates").status_code in (401, 403)
    assert stranger.post("/api/workflows/runs", json={}).status_code in (401, 403)
    assert w.post("/api/workflows/templates/lead_followup/preview", {"subject_id": "x"}).json()["detail"]["error"] == "unavailable"
    declared = {c["capability_id"] for c in w.get("/api/context/declarations").json()["capabilities"]}
    assert {t.spec.capability_id for t in TEMPLATES.values()} <= declared


def test_the_desktop_offers_the_payment_correction_only_as_a_team_deployment_workflow(tmp_path, monkeypatch):
    """Owner decision 2026-12-18: on the installed app one person can never be a second approver, so template 4 is listed as needing one,
    with no Run and no Run with sample data. Its records, preview and launch are refused there; the other three stay available."""
    from tests._desktop_world import DesktopWorld
    monkeypatch.delenv("AGENTIC_OS_TENANT_LIMITS", raising=False)                  # the installed app has no tenants
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    rows = {r["id"]: r for r in w.get("/api/workflows/templates").json()["templates"]}
    pc = rows["payment_correction"]
    assert pc["availability"] == "team_only" and pc["ready"] is False and pc["second_approver"] is True
    assert pc["unavailable_title"] == "Needs a second approver \u2014 available on team deployments" and pc["unavailable_why"]
    assert {i: r["availability"] for i, r in rows.items() if i != "payment_correction"} == dict.fromkeys(
        ("lead_followup", "invoice_recovery", "support_escalation"), "available")
    for method, path, body in (("get", "/api/workflows/templates/payment_correction/candidates", None),
                               ("get", "/api/workflows/templates/payment_correction/candidates?sample=1", None),
                               ("post", "/api/workflows/templates/payment_correction/preview", {"subject_id": "PAY-1"}),
                               ("post", "/api/workflows/runs", {"template_id": "payment_correction", "subject_id": "PAY-1", "digest": "x" * 64,
                                                                "sample": True})):
        r = w.get(path) if method == "get" else w.post(path, body)
        assert r.status_code == 403 and r.json()["detail"]["error"] == "refused", (path, r.status_code, r.text[:200])
        assert "team deployments" in r.json()["detail"]["detail"]


def test_a_runner_for_one_person_refuses_a_template_that_needs_a_second_approver(tmp_path):
    s = Setup(tmp_path)
    s.runner.single_person = True
    for call in (lambda: s.runner.candidates("payment_correction", sample=True),
                 lambda: s.runner.preview("payment_correction", "PAY-1", person=LAUNCHER),
                 lambda: s.runner.launch("payment_correction", "PAY-1", person=LAUNCHER, digest="x", sample=True)):
        with pytest.raises(WorkflowError) as e:
            call()
        assert e.value.code == "refused"
    assert TEMPLATES["payment_correction"].spec.second_approver
    assert not any(TEMPLATES[t].spec.second_approver for t in ("lead_followup", "invoice_recovery", "support_escalation"))


def test_the_approval_card_lists_each_change_and_the_exact_message(tmp_path):
    from agentic_os.projects.approval_center import ApprovalCenter, Person
    s = Setup(tmp_path)
    r = s.launch("lead_followup", s.world.dana)
    p = s.runner.preview("lead_followup", s.world.dana, person=LAUNCHER)
    card = ApprovalCenter(writes=s.writes).card(Person(APPROVER), "writes", r["stages"][0]["request_id"])
    assert card.title.startswith("Lead to follow-up: Dana Lead") and card.application == "Workflows"
    shown = dict(card.changes)
    assert shown["Change 1 of 2 (chatwoot)"].endswith(f"“{p['draft']['text']}”") and "Change 2 of 2 (twenty)" in shown
    assert "steps" not in shown and '"support.request_outreach"' in card.technical


def test_the_list_of_records_masks_addresses_and_an_execution_authorization_is_never_a_person(tmp_path, monkeypatch):
    import base64
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agentic_os.workflows import routes
    monkeypatch.setenv("OPERATOR_BASIC_AUTH", "operator:" + "p" * 32)
    s = Setup(tmp_path)
    app = FastAPI()
    routes.mount(app, s.runner, lambda request: "operator" if request.headers.get("authorization", "").startswith("Basic ") else "")
    c = TestClient(app)
    basic = {"Authorization": "Basic " + base64.b64encode(("operator:" + "p" * 32).encode()).decode()}
    rows = c.get("/api/workflows/templates/lead_followup/candidates?sample=true", headers=basic).json()["candidates"]
    assert rows and "@" not in json.dumps(rows)
    assert c.get("/api/workflows/templates", headers={**basic, "X-Execution-Authorization": "x"}).status_code == 403
    assert c.get("/api/workflows/templates").status_code == 401
    two = c.get("/api/workflows/templates", headers=[("Authorization", basic["Authorization"]), ("Authorization", "Bearer junk")])
    assert two.status_code == 400


def test_an_unrelated_reply_after_a_reservation_is_not_taken_for_the_message(tmp_path, monkeypatch):
    """The send failed after its reservation; then someone replied to the customer about something else; then the local records were lost.
    The reply does not carry the approved text's mark, so the run does not report "already sent": it stops for a check, and sends nothing."""
    from agentic_os.governed_writes.apps import NotApplied
    w = World()
    first = Setup(tmp_path, w, sub="first")
    w.cw.fail["send_message"] = NotApplied("422 from the application")
    first.decide(first.launch("lead_followup", w.dana))
    w.cw.fail.clear()
    conv = next(c["id"] for c in w.cw.convs.values() if w.cw.contacts[c["contact_id"]]["email"] == "dana.lead@example.invalid")
    w.cw.send_message(conv, "About your other question: yes, Tuesday works.")
    monkeypatch.setenv("AGENTIC_OS_AUTHORITY_DB", str(tmp_path / "authority-new.db"))
    again = Setup(tmp_path, w, sub="second")
    r = again.decide(again.launch("lead_followup", w.dana))
    assert r["state"] == "needs_attention" and r["stages"][0]["result"]["state"] == "outcome_unknown"
    assert [m["content"] for m in w.cw.outgoing_to("dana.lead@example.invalid")] == ["About your other question: yes, Tuesday works."]
    assert w.tw.notes_of("person", w.dana) == []                                    # no "Follow-up sent" for what was not sent


def test_people_are_one_person_whatever_the_spelling_of_their_name(monkeypatch):
    from agentic_os.governed_writes import people
    monkeypatch.setenv(people.ENV, json.dumps({"Robin": ["operator"], "robin ": ["admin"]}))
    assert people.person_of("operator") == "" and "not known" in people.separation_refusal("operator", "admin")
    monkeypatch.setenv(people.ENV, json.dumps({"Robin": ["operator", "ADMIN"], "sam": ["approver:acme"]}))
    assert people.person_of("admin") == people.person_of("operator") == "robin"
    assert "cannot decide" in people.separation_refusal("operator", "Admin")
    assert people.separation_refusal("operator", "approver:acme") == ""
    assert "second person" in people.another_decider("sam", "acme", only=("approver:acme",))      # only sam decides here


@pytest.mark.parametrize("tid", ["lead_followup", "invoice_recovery"])
def test_preview_follows_the_existing_business_key(tmp_path, tid):
    s = Setup(tmp_path)
    subject = s.world.dana if tid == "lead_followup" else f"erpnext:{s.world.invoice}"

    def preview():
        return s.runner.preview(tid, subject, person=LAUNCHER)

    original = preview()
    assert original["can_launch"]
    run = s.launch(tid, subject)
    busy = preview()
    assert not busy["can_launch"] and "already proposed" in busy["blocked"][0]
    with pytest.raises(WorkflowError) as error:
        s.runner.launch(tid, subject, person=LAUNCHER, digest=original["digest"])
    assert error.value.code == "duplicate"
    s.decide(run, approve=False)
    assert preview()["can_launch"]
    with pytest.raises(WorkflowError) as error:
        s.runner.launch(tid, subject, person=LAUNCHER, digest=busy["digest"])
    assert error.value.code == "conflict"
    s.decide(s.launch(tid, subject))
    assert not preview()["can_launch"]


def test_preview_holder_is_tenant_scoped_in_a_shared_workflow_database(tmp_path):
    s = Setup(tmp_path)
    subject = s.world.dana
    s.launch("lead_followup", subject)
    assert not s.runner.preview("lead_followup", subject, person=LAUNCHER)["can_launch"]
    other = WorkflowRunner(s.writes, s.conns, tmp_path / "a" / "writes", tenant="other", context_store=s.context)
    assert other.preview("lead_followup", subject, person=LAUNCHER)["can_launch"]
