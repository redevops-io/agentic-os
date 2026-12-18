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

LAUNCHER, APPROVER, TENANT = "requester:acme", "approver:acme", "acme"
AMBIENT = ("OPERATOR_BASIC_AUTH", "OUTREACH_BASIC_AUTH", "OPERATOR_BASIC_AUTH_USER", "OPERATOR_BASIC_AUTH_PASS", "AGENTIC_OS_CONTROL_TOKEN",
           "AGENTIC_OS_APPROVER_TOKENS", "AGENTIC_OS_TENANT_LIMITS", "AGENTIC_OS_PERMISSIONS", "CR_PERMISSIONS", "PERMISSIONS_KEY", "PERMISSIONS_DIR")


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
    def __init__(self, tmp_path, world=None, *, another=None, sub="a"):
        self.world = world or World()
        self.writes = GovernedWrites(tmp_path / sub / "writes", self.world.writers(), ttl_s=3600)
        self.context = UserContextStore(tmp_path / sub / "context")
        self.conns = FakeConnections(self.world)
        self.runner = WorkflowRunner(self.writes, self.conns, tmp_path / sub / "writes", tenant=TENANT, context_store=self.context,
                                     today=lambda: dt.date(2026, 12, 18), another_approver=another)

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
    assert s.runner.cancel(r["run_id"], person=LAUNCHER)["state"] == "cancelled"
    stage = r["stages"][0]
    shown = s.writes.get(stage["request_id"], tenant=TENANT, for_approver=True)
    try:
        s.writes.decide(stage["request_id"], approve=True, digest=shown["digest"], approver=APPROVER, tenant=TENANT,
                        principal=principal_of_signed_in(APPROVER, TENANT, method="projects-sign-in"))
    except WriteError:
        pass
    assert w.cw.outgoing_to("dana.lead@example.invalid") == [] and w.tw.notes_of("person", w.dana) == []
    assert s.writes.get(stage["request_id"], tenant=TENANT)["state"] in ("failed", "rejected", "pending", "expired")
    after = s.runner.run(r["run_id"])
    assert after["state"] == "cancelled"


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


# ── separation of duties (template 4 and any stage that declares it) ─────────────
@pytest.fixture
def sod_template(monkeypatch):
    """A stage that declares separation of duties, on an ordinary action (the payment correction's own fakes live in
    tests/test_payment_correction.py; its real-services run is packaging/acceptance/workflows)."""
    from agentic_os.workflows import templates as T
    from agentic_os.workflows.spec import Plan, Stage
    base = T.TEMPLATES["payment_correction"]

    def plan(env, subject_id):
        p = Plan("payment_correction", {"id": subject_id, "label": subject_id, "sample": True})
        p.stages.append(Stage("correction", "Correct it", "erp.request_comment",
                              {"doctype": "Sales Invoice", "name": subject_id, "text": "Corrected."}, ["payment_correction", subject_id],
                              ["correct"], separation_of_duties=True))
        return p
    import dataclasses
    steps = tuple(dataclasses.replace(st, action="erp.request_comment") if st.kind == "write" else st for st in base.spec.steps)
    spec = dataclasses.replace(base.spec, steps=steps)
    monkeypatch.setitem(T.TEMPLATES, "payment_correction", T.Template(spec, base.context, lambda env, sample: [], plan))
    monkeypatch.setattr("agentic_os.workflows.runner.TEMPLATES", T.TEMPLATES)


def test_a_separation_of_duties_stage_is_blocked_where_nobody_else_can_approve(tmp_path, sod_template):
    s = Setup(tmp_path, another=lambda person: False)
    p = s.runner.preview("payment_correction", s.world.invoice, person=LAUNCHER)
    assert not p["can_launch"] and "second person" in p["blocked"][0]


def test_the_person_who_launched_a_correction_cannot_approve_or_refuse_it(tmp_path, sod_template):
    s = Setup(tmp_path, another=lambda person: True)
    w = s.world
    r = s.launch("payment_correction", w.invoice)
    rid = r["stages"][0]["request_id"]
    assert s.writes.get(rid, tenant=TENANT, for_approver=True)["proposed_by"] == LAUNCHER
    for approve in (True, False):
        with pytest.raises(WriteError) as e:
            s.decide(r, approve=approve, who=LAUNCHER)
        assert e.value.code == "refused" and "separation of duties" in e.value.detail
    assert w.erp.comments("Sales Invoice", w.invoice) == []
    r = s.decide(r, who=APPROVER)
    assert r["state"] == "completed" and r["stages"][0]["result"]["decided_by"] == APPROVER
    assert len(w.erp.comments("Sales Invoice", w.invoice)) == 1


def test_a_named_proposer_is_part_of_what_is_approved_and_skips_standing_preauthorization(tmp_path):
    from agentic_os.agent_gateway.agent_tokens import record_authority
    import os
    import time
    w = World()
    writes = GovernedWrites(tmp_path / "w", w.writers(), ttl_s=3600)
    now = time.time()
    record_authority(os.environ["AGENTIC_OS_AUTHORITY_DB"], "a1", ["erp.propose"], tenant=TENANT, issued_at=now, expires_at=now + 3600)
    args = {"doctype": "Sales Invoice", "name": w.invoice, "text": "x"}
    plain = writes.request(tenant=TENANT, requester="agent:a1", action="erp.request_comment", inputs=args, idempotency_key="k-1")
    named = writes.request(tenant=TENANT, requester="agent:a1", action="erp.request_comment", inputs=args, idempotency_key="k-2",
                           on_behalf_of=LAUNCHER)
    a = writes.get(plain["request_id"], tenant=TENANT, for_approver=True)
    b = writes.get(named["request_id"], tenant=TENANT, for_approver=True)
    assert a["proposed_by"] == "" and b["proposed_by"] == LAUNCHER and a["digest"] != b["digest"]


# ── the routes ───────────────────────────────────────────────────────────────────
def test_routes_list_preview_launch_follow_and_only_people_launch(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agentic_os.workflows import routes
    s = Setup(tmp_path)
    app = FastAPI()
    policies = routes.mount(app, s.runner, lambda request: request.headers.get("x-person", ""))
    assert {p.access for p in policies.values()} == {"human_only"} and len(policies) == 3
    c = TestClient(app)
    assert c.get("/api/workflows/templates").status_code == 401
    h = {"x-person": LAUNCHER}
    assert {t["id"] for t in c.get("/api/workflows/templates", headers=h).json()["templates"]} == set(TEMPLATES)
    p = c.post("/api/workflows/templates/lead_followup/preview", json={"subject_id": s.world.dana}, headers=h).json()
    bad = c.post("/api/workflows/runs", json={"template_id": "lead_followup", "subject_id": s.world.dana, "digest": "0" * 64}, headers=h)
    assert bad.status_code == 409
    r = c.post("/api/workflows/runs", json={"template_id": "lead_followup", "subject_id": s.world.dana, "digest": p["digest"],
                                            "sample": True}, headers=h).json()
    assert r["state"] == "waiting_approval"
    assert c.get(f"/api/workflows/runs/{r['run_id']}", headers=h).json()["run_id"] == r["run_id"]
    assert [x["run_id"] for x in c.get("/api/workflows/runs", headers=h).json()["runs"]] == [r["run_id"]]
    again = c.post("/api/workflows/runs", json={"template_id": "lead_followup", "subject_id": s.world.dana, "digest": p["digest"]}, headers=h)
    assert again.status_code == 409 and again.json()["detail"]["error"] == "duplicate"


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
