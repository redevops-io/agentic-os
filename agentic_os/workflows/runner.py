"""Runs a workflow template on the kernel's own machinery: nothing here performs a write.

    list templates -> candidates (records one run can be about) -> preview (the plan, its digest) -> launch -> follow -> done

What each piece is, and whose it is:

* **Reads** go to the applications the person connected (``connections.Connections``), at the moment of use.
* **Context** is the person's own entries for this template, resolved with ``agentic_os.user_context.resolve`` against the keys the template
  declares (nothing undeclared is read; switched-off entries are not used); the plan lists each entry it used.
* **Writes** are governed writes (``GovernedWrites.request``): each stage of a run is ONE request a person approves on a digest of exactly
  what will be written, in the same Approvals list as every other proposal, performed once by the Mission Runtime and read back. Nothing is
  written without that approval; a refused or expired request writes nothing.
* **Authority.** A run proposes as its own agent, ``agent:workflow-<run>``, whose stored authority (mission-authority/v1) the person gives by
  launching it: exactly the governed actions of that template, for one day at most, no delegation, no spend. Ending the run (done, stopped,
  cancelled) revokes it, so nothing it proposed can be approved afterwards. An authority store that cannot be used refuses the launch.
* **Business keys** (``agent_gateway.business_keys``, in the authority ledger): each stage is reserved under the tenant by its business key
  (the lead, the invoice, the conversation, the payment) before it is proposed. A second run about the same subject is refused before
  anything is proposed, whoever launches it; a stage that was refused, expired or failed with nothing written returns its key; a write whose
  outcome is unknown keeps it held and is NEVER repeated by itself (``reconcile_unknown`` is not offered here).
* **Separation of duties.** A stage marked so is proposed on behalf of the person who launched the run (``on_behalf_of``): that PERSON cannot
  approve it with any of their credentials (``governed_writes.people``), and a launch where no other known person could is refused.
* **Who launches.** A person of this run's tenant who may decide its changes: never a requester credential, an agent, or another tenant's
  approver (the routes check the same before anything is read).
* **Revalidation.** Following a run (``refresh``, and after each decision on one of its requests) asks the governed writes what became of its
  requests before anything else happens. Reading a run (``run``, ``runs``) changes nothing.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from agentic_os.governed_writes.apps import NotApplied, OutcomeUnknown

from .connections import Connections, link
from .spec import KeyUnavailable, Plan
from .templates import TEMPLATES, Env, Template, is_sample

#: governed-write states -> what they mean for the stage of a run
_FINAL = {"executed_verified": "done", "no_change": "done", "executed_unverified": "done_unverified", "previewed": "previewed",
          "rejected": "refused", "expired": "expired", "failed": "failed", "outcome_unknown": "outcome_unknown", "withdrawn": "cancelled"}
_RETURNS_KEY = ("previewed", "refused", "expired", "failed", "cancelled")   # nothing was written: the business key is free again
RUN_TTL_S = 24 * 3600.0
WAITING = "waiting_approval"


class WorkflowError(Exception):
    """A refusal with a stable ``code``: not_found | invalid | conflict | unavailable | refused | blocked | duplicate."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


def _canonical(v: Any) -> bytes:
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


TEAM_ONLY_TITLE = "Needs a second approver — available on team deployments"
TEAM_ONLY_WHY = ("Another person must approve this change, and on this app you are the only person, so it runs on a team deployment "
                 "where a second, verified person approves it.")


def key_tag(digest: str) -> str:
    """What a stage writes into the application to mark its business key (``wf-`` and 16 hex of the business digest)."""
    return "wf-" + digest[3:19]


class WorkflowRunner:
    def __init__(self, writes: Any, connections: Connections, state_dir: "str | Path", *, tenant: str,
                 context_store: Any = None, clock: Callable[[], float] = time.time, today: Optional[Callable[[], _dt.date]] = None,
                 approvals_path: Callable[[str], str] = lambda rid: f"/approvals?request={rid}",
                 deciders: Optional[tuple] = None, single_person: bool = False) -> None:
        self.writes, self.connections, self.tenant = writes, connections, tenant
        self.deciders = deciders                       # the credentials that decide here, where that is fixed (the installed app)
        self.single_person = single_person             # the installed app: one person, so a second approver can never exist
        self.context_store, self.clock = context_store, clock
        self.today = today or (lambda: _dt.datetime.fromtimestamp(self.clock()).date())
        self.approvals_path = approvals_path
        self._lock = threading.RLock()
        root = Path(state_dir)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / "workflow-runs.sqlite"
        if not path.exists():
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        # the two lookups the governed writes make from their own threads (launcher_of, on_decided) use their own connection under their
        # own lock: never self._db outside self._lock, and never self._lock from inside the governed writes' lock (that order would deadlock
        # with a run that holds self._lock while it proposes a write)
        self._read_lock = threading.Lock()
        self._read_db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
        self._read_db.row_factory = sqlite3.Row
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, template TEXT NOT NULL, tenant TEXT NOT NULL, launched_by TEXT NOT NULL,
              sample INTEGER NOT NULL, subject TEXT NOT NULL, plan TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
              created REAL NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS stages(run_id TEXT NOT NULL, stage TEXT NOT NULL, idx INTEGER NOT NULL, key_digest TEXT NOT NULL,
              lease_id TEXT NOT NULL DEFAULT '', request_id TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}',
              PRIMARY KEY(run_id, stage));""")
        # the governed writes name the person behind a run's writes, and tell the run when one of its requests was decided
        if hasattr(writes, "launched_by"):
            writes.launched_by = self.launcher_of
        if isinstance(getattr(writes, "listeners", None), list):
            writes.listeners.append(self.on_decided)

    # ── the machinery underneath ─────────────────────────────────────────────────
    @property
    def guard(self) -> Any:
        return getattr(getattr(self.writes, "runtime", None), "authority", None)

    def _keys(self) -> Any:
        from agentic_os.agent_gateway.business_keys import BusinessKeys  # noqa: PLC0415
        guard = self.guard
        if guard is None:
            raise WorkflowError("unavailable", "this installation keeps no authority records, so a workflow cannot be given authority to "
                                               "propose anything (AGENTIC_OS_AUTHORITY_DB)")
        return BusinessKeys(guard, clock=self.clock)

    @staticmethod
    def requester(run_id: str) -> str:
        return f"agent:workflow-{run_id}"

    def _issue_authority(self, run_id: str, template: Template, person: str) -> None:
        from agentic_os.agent_gateway.agent_tokens import envelope_key  # noqa: PLC0415
        from agentic_os.mission.authority import AuthorityEnvelope, AutonomyBudget, Grant  # noqa: PLC0415
        actions = sorted({s.action for s in template.spec.steps if s.kind == "write"} | {"workflows.request_steps"})
        now = self.clock()
        env = AuthorityEnvelope(
            tenant=self.tenant, principal=self.requester(run_id), mission_id=envelope_key(f"workflow-{run_id}"),
            goal=f"workflow {template.spec.id} launched by {person}", grants=tuple(Grant(capability=a, max_tier=1) for a in actions),
            budget=AutonomyBudget(usd=0.0, max_actions=20, max_children=0, max_depth=0, max_parallel=1), may_delegate=False,
            issued_at=now, expires_at=now + min(RUN_TTL_S, float(getattr(self.writes, "ttl_s", RUN_TTL_S)) + 600.0))
        try:
            self.guard.envelopes.put(env)
        except Exception as e:  # noqa: BLE001 - authority that cannot be recorded is no authority: refuse
            raise WorkflowError("unavailable", f"the run's authority could not be recorded ({type(e).__name__}); nothing was proposed") from None

    def _revoke(self, run_id: str) -> bool:
        """Revoke the run's authority. False when that could not be recorded (it still expires by itself, within a day)."""
        from agentic_os.agent_gateway.agent_tokens import envelope_key  # noqa: PLC0415
        try:
            self.guard.envelopes.revoke(envelope_key(f"workflow-{run_id}"))
            return True
        except Exception:  # noqa: BLE001 - said to the person (cancel refuses; a finished run notes it)
            return False

    def launcher_of(self, requester: str) -> str:
        """The person who launched the run this requester (``agent:workflow-<run>``) is, or ""."""
        prefix = "agent:workflow-"
        if not str(requester or "").startswith(prefix):
            return ""
        with self._read_lock:
            row = self._read_db.execute("SELECT launched_by FROM runs WHERE id=?", (requester[len(prefix):],)).fetchone()
        return str(row["launched_by"]) if row else ""

    def launcher_refusal(self, person: str) -> str:
        """Why this person may not launch, see or stop runs of this tenant, or ""."""
        from agentic_os.agent_gateway.principals import is_agent_principal  # noqa: PLC0415
        role, _, tenant = str(person or "").partition(":")
        if not person or is_agent_principal(person):
            return "a workflow is launched by an identified person"
        if role == "requester" and tenant:
            return "a requester credential does not launch, see or stop workflows: they give the authority to propose changes (sign in as an approver)"
        if role == "approver" and tenant and tenant != self.tenant:
            return "workflows on this deployment belong to another tenant"
        return ""

    # ── templates and plans ──────────────────────────────────────────────────────
    def template(self, template_id: str) -> Template:
        t = TEMPLATES.get(template_id)
        if t is None:
            raise WorkflowError("not_found", "no such workflow template")
        return t

    def team_only(self, t: Template) -> bool:
        """A template that needs a second approver cannot run where there is one person (the installed app): it is not offered there."""
        return self.single_person and t.spec.second_approver

    def _runnable(self, template_id: str) -> Template:
        t = self.template(template_id)
        if self.team_only(t):
            raise WorkflowError("refused", f"{TEAM_ONLY_TITLE}. {TEAM_ONLY_WHY}")
        return t

    def templates(self) -> List[Dict[str, Any]]:
        from agentic_os.governed_writes.workflow_actions import messages_allowed  # noqa: PLC0415
        connected = self.connections.connected()
        out = []
        for t in TEMPLATES.values():
            row = t.spec.public(connected)
            row["context_keys"] = [k.public() for k in t.context.keys]
            problems = [why for why in (self.connections.problem(n.app) for n in t.spec.needs) if why]
            if problems:
                row["problems"] = problems
            if _sends_messages(t) and not messages_allowed():
                row["ready"], row["missing"] = False, row["missing"] + ["messages to customers (turned off on this installation)"]
            if t.spec.id == "payment_correction":
                from agentic_os.governed_writes import payment_correction  # noqa: PLC0415
                if not payment_correction.enabled():
                    row["ready"], row["missing"] = False, row["missing"] + ["bank statements"]
            if self.team_only(t):
                row.update(ready=False, availability="team_only", unavailable_title=TEAM_ONLY_TITLE, unavailable_why=TEAM_ONLY_WHY)
            out.append(row)
        return out

    def _env(self, t: Template) -> Env:
        from agentic_os.user_context import resolve  # noqa: PLC0415
        entries = []
        if self.context_store is not None:
            try:
                entries = self.context_store.list(enabled=True)
            except Exception:  # noqa: BLE001 - a context that cannot be read is not used; the plan says so
                entries = []
        res = resolve(t.context, entries, workflow_id=t.spec.capability_id)
        clients = {n.app: self.connections.client(n.app) for n in t.spec.needs}
        missing = [n.app for n in t.spec.needs if n.required and clients.get(n.app) is None]
        if missing:
            problems = [why for why in (self.connections.problem(a) for a in missing) if why]
            raise WorkflowError("unavailable", " ".join(problems) if problems else f"connect {', '.join(missing)} first (Apps)")
        return Env(clients=clients, context=res, today=self.today(), web=self.connections.web, tenant=self.tenant)

    def candidates(self, template_id: str, *, sample: bool = False) -> List[Dict[str, Any]]:
        t = self._runnable(template_id)
        env = self._env(t)
        try:
            return t.candidates(env, sample)[:50]
        except (NotApplied, OutcomeUnknown) as e:
            raise WorkflowError("unavailable", str(e)) from None

    def _plan(self, t: Template, subject_id: str, person: str) -> Plan:
        from agentic_os.governed_writes.workflow_actions import messages_allowed  # noqa: PLC0415
        from .spec import stage_key  # noqa: PLC0415
        env = self._env(t)
        try:
            plan = t.plan(env, str(subject_id))
            if _sends_messages(t) and not messages_allowed():
                plan.blocked.append("messages to customers are turned off on this installation (AGENTIC_OS_WORKFLOWS)")
            plan.context = list(env.used)
            if any(s.separation_of_duties for s in plan.stages):
                why = self.another_approver(person)
                if why:
                    plan.blocked.append(why)
            for st in plan.stages:                                # the business key goes into every write that carries one
                st.inputs = json.loads(json.dumps(st.inputs))
                keyed = [step for step in st.inputs.get("steps", []) if "key" in step.get("inputs", {})]
                for step in keyed:
                    step["inputs"]["key"] = stage_key(t.spec.id, st.stage, st.key_values)
                if keyed:                                         # what the key is checked against when it is written
                    st.inputs["stage"], st.inputs["subject"] = st.stage, [str(v) for v in st.key_values]
        except KeyUnavailable as e:
            raise WorkflowError("unavailable", str(e)) from None
        except (NotApplied, OutcomeUnknown) as e:
            raise WorkflowError("unavailable", f"{e}") from None
        except (KeyError, ValueError, TypeError) as e:
            raise WorkflowError("invalid", f"that record cannot be used for this workflow ({type(e).__name__})") from None
        return plan

    def another_approver(self, person: str) -> str:
        """"" when a PERSON other than ``person`` can decide this tenant's changes (``governed_writes.people``: credentials are mapped to
        people, one person's several credentials are one person, and a credential nobody named is nobody); otherwise why not."""
        from agentic_os.governed_writes.people import another_decider  # noqa: PLC0415
        return another_decider(person, self.tenant, only=self.deciders)

    def preview(self, template_id: str, subject_id: str, *, person: str) -> Dict[str, Any]:
        shown, _ = self._preview(template_id, subject_id, person)
        return shown

    def _preview(self, template_id: str, subject_id: str, person: str) -> tuple[Dict[str, Any], bool]:
        refused = self.launcher_refusal(person)
        if refused:
            raise WorkflowError("refused", refused)
        t = self._runnable(template_id)
        plan = self._plan(t, subject_id, person)
        body = plan.public()
        # Availability is advisory in the UI. Launch repeats the read under its own lock.
        held = []
        if self.guard is None:
            body["blocked"] = [*plan.blocked, "this installation has no authority records for launching a workflow"]
        elif not plan.blocked and plan.stages:
            from agentic_os.agent_gateway.business_keys import business_digest  # noqa: PLC0415
            keys = self._keys()
            with self._lock:
                for st in body["stages"]:
                    capability = f"workflow:{template_id}.{st['stage']}"
                    digest = business_digest(capability, {"subject": st["business_key"]}, ("subject",))
                    if keys.open_lease(self.tenant, capability, digest) or self._holder(digest):
                        held.append(st["title"])
            if held:
                body["blocked"] = [f"already proposed for this record ({', '.join(held)}): check the existing run before continuing"]
        return {**body, "digest": hashlib.sha256(_canonical(body)).hexdigest(), "template_title": t.spec.title,
                "approvals": [{"stage": s.stage, "title": s.title, "separation_of_duties": s.separation_of_duties} for s in plan.stages],
                "can_launch": not body["blocked"] and bool(plan.stages)}, bool(held)

    # ── launching ────────────────────────────────────────────────────────────────
    def launch(self, template_id: str, subject_id: str, *, person: str, digest: str, sample: bool = False) -> Dict[str, Any]:
        refused = self.launcher_refusal(person)
        if refused:
            raise WorkflowError("refused", refused)
        t = self._runnable(template_id)
        keys = self._keys()
        with self._lock:
            shown, duplicate = self._preview(template_id, subject_id, person)
            if duplicate:
                raise WorkflowError("duplicate", shown["blocked"][0])
            if shown["digest"] != digest:
                raise WorkflowError("conflict", "what this workflow would do changed since it was shown: preview it again")
            if shown["blocked"]:
                raise WorkflowError("blocked", "; ".join(shown["blocked"])[:600])
            if not shown["stages"]:
                raise WorkflowError("blocked", "there is nothing to propose for this record")
            if sample and not shown["subject"].get("sample"):
                raise WorkflowError("refused", "“Run with sample data” only runs on sample records; choose Run for this one")
            from agentic_os.agent_gateway.business_keys import business_digest  # noqa: PLC0415
            run_id = "wr_" + secrets.token_hex(8)
            self._issue_authority(run_id, t, person)
            now = self.clock()
            self._db.execute("INSERT INTO runs(id,template,tenant,launched_by,sample,subject,plan,digest,state,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (run_id, template_id, self.tenant, person, int(bool(sample)), json.dumps(shown["subject"]), json.dumps(shown),
                              digest, "running", now, now))
            for i, st in enumerate(shown["stages"]):
                d = business_digest(f"workflow:{template_id}.{st['stage']}", {"subject": st["business_key"]}, ("subject",))
                self._db.execute("INSERT INTO stages(run_id,stage,idx,key_digest,state) VALUES(?,?,?,?,?)", (run_id, st["stage"], i, d, "not_started"))
            return self._advance(run_id, keys)

    def _holder(self, digest: str) -> str:
        """Only this tenant's runs block its preview. Keep orphan stages held until their owner is known."""
        row = self._db.execute(
            "SELECT s.run_id FROM stages s LEFT JOIN runs r ON r.id=s.run_id "
            "WHERE s.key_digest=? AND (r.tenant=? OR r.id IS NULL) "
            "AND s.state NOT IN ('refused','expired','failed','previewed','cancelled','not_proposed') LIMIT 1",
            (digest, self.tenant),
        ).fetchone()
        return str(row["run_id"]) if row else ""

    # ── following ────────────────────────────────────────────────────────────────
    def _advance(self, run_id: str, keys: Any = None) -> Dict[str, Any]:
        run = self._db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            raise WorkflowError("not_found", "no such run")
        if run["state"] == "cancelled":                          # its request may still be decided or expire: follow it, so its key is settled
            waiting = self._db.execute("SELECT * FROM stages WHERE run_id=? AND state=?", (run_id, WAITING)).fetchall()
            if waiting:
                keys = keys or self._keys()
                for row in waiting:
                    self._follow(run, row, keys)
            return self._view(run_id)
        if run["state"] in ("completed", "completed_with_problems", "stopped", "needs_attention", "duplicate"):
            return self._view(run_id)
        keys = keys or self._keys()
        plan = json.loads(run["plan"])
        template = TEMPLATES[run["template"]]
        stages = {s["stage"]: s for s in plan["stages"]}
        for row in self._db.execute("SELECT * FROM stages WHERE run_id=? ORDER BY idx", (run_id,)).fetchall():
            st = stages[row["stage"]]
            state = row["state"]
            if state == "not_started":
                state = self._submit(run, row, st, template, keys)
            if state == WAITING:
                state = self._follow(run, row, keys)
            if state == WAITING:
                self._set_run(run_id, WAITING)
                return self._view(run_id)
            if state not in ("done", "done_unverified"):
                final = {"outcome_unknown": "needs_attention", "duplicate": "duplicate"}.get(state, "stopped")
                self._finish(run_id, final)
                return self._view(run_id)
        states = [r["state"] for r in self._db.execute("SELECT state FROM stages WHERE run_id=?", (run_id,)).fetchall()]
        self._finish(run_id, "completed" if all(s == "done" for s in states) else "completed_with_problems")
        return self._view(run_id)

    def _submit(self, run: sqlite3.Row, row: sqlite3.Row, st: Mapping[str, Any], template: Template, keys: Any) -> str:
        run_id, cap = run["id"], f"workflow:{template.spec.id}.{row['stage']}"
        lease = row["lease_id"]
        if not lease:
            lease, held = keys.claim(self.tenant, cap, row["key_digest"], request_id=run_id, subject=self.requester(run_id))
            if not lease:
                self._stage(run_id, row["stage"], state="duplicate", result={"note": "already done or under way for this record: nothing was proposed",
                                                                              "held_by": str((held or {}).get("meta", {}).get("request_id") or "")})
                return "duplicate"
            if not keys.dispatch(lease):
                keys.give_back(lease, False)
                self._stage(run_id, row["stage"], state="failed", result={"note": "the business key could not be taken: nothing was proposed"})
                return "failed"
            self._stage(run_id, row["stage"], lease_id=lease)
        from agentic_os.governed_writes.service import WriteError  # noqa: PLC0415
        try:
            view = self.writes.request(tenant=self.tenant, requester=self.requester(run_id), action=st["action"], inputs=st["inputs"],
                                       idempotency_key=f"wf-{run_id}-{row['stage']}",
                                       on_behalf_of=run["launched_by"] if st.get("separation_of_duties") else "")
        except WriteError as e:
            keys.give_back(lease, True)                          # nothing was proposed, so nothing was written
            self._stage(run_id, row["stage"], state="failed", result={"note": f"not proposed: {e.detail}"[:600], "code": e.code})
            return "failed"
        self._stage(run_id, row["stage"], request_id=view["request_id"], state=WAITING, result=self._result(view))
        return WAITING

    def _follow(self, run: sqlite3.Row, row: sqlite3.Row, keys: Any) -> str:
        from agentic_os.governed_writes.service import WriteError  # noqa: PLC0415
        rid = self._db.execute("SELECT request_id, lease_id FROM stages WHERE run_id=? AND stage=?", (run["id"], row["stage"])).fetchone()
        try:
            view = self.writes.get(rid["request_id"], tenant=self.tenant)
        except WriteError:
            return WAITING                                       # unreadable now: asked again next time, nothing assumed
        state = _FINAL.get(view["state"])
        if state is None:
            return WAITING
        if state in ("done", "done_unverified"):
            keys.answered(rid["lease_id"])                        # the business action is open: a second one is refused
        elif state == "outcome_unknown":
            keys.unknown(rid["lease_id"])                         # held, and never repeated by itself
        elif state in _RETURNS_KEY:
            keys.give_back(rid["lease_id"], True)
        self._stage(run["id"], row["stage"], state=state, result=self._result(view))
        return state

    @staticmethod
    def _result(view: Mapping[str, Any]) -> Dict[str, Any]:
        return {k: view.get(k) for k in ("request_id", "state", "summary", "decided_by", "proposed_by", "record", "read_back", "note",
                                          "executed", "verified")}

    def _stage(self, run_id: str, stage: str, **fields: Any) -> None:
        if "result" in fields:
            fields["result"] = json.dumps(fields["result"])
        sets = ", ".join(f"{k}=?" for k in fields)
        self._db.execute(f"UPDATE stages SET {sets} WHERE run_id=? AND stage=?", (*fields.values(), run_id, stage))
        self._db.execute("UPDATE runs SET updated=? WHERE id=?", (self.clock(), run_id))

    def _set_run(self, run_id: str, state: str, note: str = "") -> None:
        self._db.execute("UPDATE runs SET state=?, note=CASE WHEN ?='' THEN note ELSE ? END, updated=? WHERE id=?",
                         (state, note, note, self.clock(), run_id))

    def _finish(self, run_id: str, state: str, note: str = "") -> None:
        self._set_run(run_id, state, note)
        if not self._revoke(run_id):
            self._set_run(run_id, state, (note + "; " if note else "") + "its authority could not be revoked now: it ends by itself within a day")

    def _own(self, run_id: str) -> sqlite3.Row:
        run = self._db.execute("SELECT * FROM runs WHERE id=? AND tenant=?", (run_id, self.tenant)).fetchone()
        if run is None:
            raise WorkflowError("not_found", "no such run")
        return run

    def cancel(self, run_id: str, *, person: str) -> Dict[str, Any]:
        """Stop a run. First its authority is revoked, so nothing it proposed can be approved any more; if that cannot be recorded the run is
        NOT cancelled and the person is told (nothing was changed). Then every request of it still waiting is withdrawn: it leaves the
        Approvals list as refused, nothing written. A request someone is deciding at that moment is followed to its end. What was already
        written stays written."""
        refused = self.launcher_refusal(person)
        if refused:
            raise WorkflowError("refused", refused)
        with self._lock:
            run = self._own(run_id)
            if run["state"] not in (WAITING, "running"):       # nothing is proposed while it is being stopped: revoke first
                return self._advance(run_id)
            if not self._revoke(run_id):
                raise WorkflowError("unavailable", "the run's authority could not be revoked, so it was not cancelled and nothing changed: try "
                                                   "again, or refuse its waiting request on the Approvals screen")
            self._set_run(run_id, "cancelled", note=f"cancelled by {person}")
            keys = self._keys()
            from agentic_os.governed_writes.service import WriteError  # noqa: PLC0415
            for row in self._db.execute("SELECT * FROM stages WHERE run_id=? AND state=?", (run_id, WAITING)).fetchall():
                try:
                    withdrawn = self.writes.withdraw(row["request_id"], tenant=self.tenant, requester=self.requester(run_id), by=person)
                except WriteError:
                    withdrawn = False
                if withdrawn:
                    keys.give_back(row["lease_id"], True)        # nothing was written under it
                    self._stage(run_id, row["stage"], state="cancelled", result={**json.loads(row["result"] or "{}"), "state": "withdrawn",
                                                                               "note": "withdrawn when the run was cancelled; nothing was changed"})
            return self._advance(run_id)

    def refresh(self, run_id: str) -> Dict[str, Any]:
        """Follow a run: what became of its requests, and the next stage proposed when one is done. Only on a person's POST, never on a read."""
        with self._lock:
            self._own(run_id)
            return self._advance(run_id)

    def on_decided(self, request_id: str) -> None:
        """A decision was recorded on a governed-write request: if it is one of this tenant's runs', follow that run."""
        with self._read_lock:
            row = self._read_db.execute("SELECT s.run_id FROM stages s JOIN runs r ON r.id=s.run_id WHERE s.request_id=? AND r.tenant=?",
                                        (str(request_id), self.tenant)).fetchone()
        if row is not None:
            self.refresh(row["run_id"])

    def run(self, run_id: str) -> Dict[str, Any]:
        """A run as it is recorded. Reading changes nothing (``refresh`` follows it)."""
        with self._lock:
            self._own(run_id)
            return self._view(run_id)

    def runs(self, *, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            ids = [r["id"] for r in self._db.execute("SELECT id FROM runs WHERE tenant=? ORDER BY created DESC LIMIT ?",
                                                      (self.tenant, max(1, min(int(limit), 100)))).fetchall()]
            return [self._view(i) for i in ids]

    def _view(self, run_id: str) -> Dict[str, Any]:
        run = self._db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        plan = json.loads(run["plan"])
        stages = []
        for row in self._db.execute("SELECT * FROM stages WHERE run_id=? ORDER BY idx", (run_id,)).fetchall():
            st = next(s for s in plan["stages"] if s["stage"] == row["stage"])
            result = json.loads(row["result"] or "{}")
            stages.append({"stage": row["stage"], "title": st["title"], "state": row["state"], "request_id": row["request_id"],
                           "approve_at": self.approvals_path(row["request_id"]) if row["state"] == WAITING else "",
                           "separation_of_duties": bool(st.get("separation_of_duties")), "result": result,
                           "links": self._links(st, result)})
        return {"run_id": run_id, "template": run["template"], "title": TEMPLATES[run["template"]].spec.title, "state": run["state"],
                "note": run["note"], "launched_by": run["launched_by"], "sample": bool(run["sample"]), "subject": json.loads(run["subject"]),
                "created_at": run["created"], "updated_at": run["updated"], "facts": plan.get("facts", []), "context": plan.get("context", []),
                "draft": plan.get("draft", {}), "notes": plan.get("notes", []), "stages": stages}

    def _links(self, st: Mapping[str, Any], result: Mapping[str, Any]) -> List[Dict[str, str]]:
        """Where to see what was written, in the real applications."""
        out: List[Dict[str, str]] = []
        steps = st["inputs"].get("steps") if st["action"] == "workflows.request_steps" else [{"action": st["action"], "inputs": st["inputs"]}]
        record = str(result.get("record") or "")
        for s in steps or []:
            a, i = s["action"], s["inputs"]
            if a in ("crm.request_note", "crm.request_task"):
                out.append({"app": "twenty", "label": "the person in Twenty", "url": link(self.connections.web("twenty"), "twenty", "person", i["person_id"])})
            elif a == "erp.request_comment":
                out.append({"app": "erpnext", "label": f"{i['doctype']} {i['name']}", "url": link(self.connections.web("erpnext"), "erpnext", i["doctype"], i["name"])})
            elif a in ("support.request_private_note", "support.request_outreach"):
                conv = i.get("conversation_id")
                if conv is None and "chatwoot:conversation/" in record:
                    conv = record.split("chatwoot:conversation/", 1)[1].split("/", 1)[0]
                cw = self.connections.client("chatwoot")
                if conv:
                    out.append({"app": "chatwoot", "label": f"conversation {conv}",
                                "url": link(self.connections.web("chatwoot"), "chatwoot", "", conv, {"account_id": getattr(cw, "account_id", "")})})
            elif a == "erp.request_draft_purchase_order" and "erpnext:" in record:
                po = record.split("erpnext:", 1)[1].split(";", 1)[0].strip()
                out.append({"app": "erpnext", "label": f"draft {po}", "url": link(self.connections.web("erpnext"), "erpnext", "Purchase Order", po)})
            elif a == "economics.request_payment_correction":
                out.append({"app": "erpnext", "label": f"Payment Entry {i['payment_entry']}",
                            "url": link(self.connections.web("erpnext"), "erpnext", "Payment Entry", i["payment_entry"])})
        return [l for l in out if l["url"]]


def _sends_messages(t: Template) -> bool:
    return any(s.action == "support.request_outreach" for s in t.spec.steps)


__all__ = ["WorkflowRunner", "WorkflowError", "key_tag", "is_sample"]
