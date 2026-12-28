"""Proposals, the human decision, and what happened: the Mission Runtime's gate, with the facts a client needs.

The approval is the runtime's: each proposal is a one-node mission bound to its capability and inputs, parked by the
mandatory gate, approved with ``MissionRuntime.approve`` (which records who, the capability and a digest of the inputs,
and expires old requests), and performed only when the node carries the runtime's ``_approval`` marker.

Beside the ledger sits one small private database: the inputs (the ledger records only their digest, so customer text can
be erased), the idempotency keys, and the outcome. The inputs are kept for ``retention_s`` after a request finishes, so a
person can still see exactly what was approved, then erased (0 erases them at once). A request is never
performed twice: the move from ``pending`` is atomic, and a write whose outcome is unknown is not sent again.

**Long actions** (``WriteAction.background``: a model rendering a video) are not performed inside the decision's own
call. The request is the job and its id the job's id: the decision claims it, a worker thread performs it through the
same runtime path, and the call returns as soon as it ends or after ``inline_wait_s``, whichever comes first, with the
state ``deciding`` and a ``job``. While it runs the worker records a heartbeat. A job whose heartbeat stops (the service
was stopped or restarted) ends ``outcome_unknown`` and is **not run again**.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from agentic_os import app_gate, approval_stores
from agentic_os.agent_gateway.agent_tokens import envelope_key_for_requester
from agentic_os.app_kit.route_authz import LOCAL_OWNER
from agentic_os.governed_writes import authorization
from agentic_os.governed_writes.actions import ACTIONS, APP_GRANTS, Outcome, reserved_marker
from agentic_os.governed_writes.apps import NotApplied
from agentic_os.governed_writes.preauthorization import PreauthorizationError, Preauthorizations, Reach, reaches
from agentic_os.mission.approval import canonical
from agentic_os.mission.authority import Action, Verdict
from agentic_os.mission.executor import Executor
from agentic_os.mission.operator_sdk import LocalOperatorClient, Operator, capability, pending_approval
from agentic_os.mission.principal import principal_of_signed_in
from agentic_os.evidence_query.authz import StaticCeiling, perm
from agentic_os.mission.registry import CapabilityRegistry
from agentic_os.mission.runtime import ApprovalError, CeilingHeld, MissionRuntime
from agentic_os.mission.integrity import LogIntegrityError, Presence, prove_integrity
from agentic_os.mission.store import EventStore
from agentic_os.mission.types import MissionState
from agentic_os.schema_check import SchemaError, validate

OPERATOR = authorization.APP
PENDING, DECIDING = "pending", "deciding"
#: where a request ends. ``no_change``: what was asked for already holds. ``previewed``: shadow mode wrote nothing.
FINAL = ("executed_verified", "executed_unverified", "no_change", "previewed", "failed", "outcome_unknown", "rejected", "expired",
         "withdrawn")
#: the note a request carries when the runtime asks again for a decision it already had (see ``_asked_again``)
ASKED_AGAIN = ("approve it again: this request was made before the app was updated, and the update binds each approval to exactly what "
               "runs; nothing was changed")
MAX_PENDING_PER_REQUESTER = 50
_STALE_DECIDING_S = 600.0
_BEAT_S = 15.0
_STALE_BEAT_S = 120.0                        # a running job beats every _BEAT_S; this long without one, its worker is gone


class _Rows:
    """A finished statement: its rows already read and the count it changed. Nothing of the connection is left open."""

    def __init__(self, rows: list, rowcount: int) -> None:
        self._rows, self.rowcount = rows, rowcount

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list:
        return list(self._rows)


class _SerialDb:
    """The service's one SQLite connection, used by request threads and job threads alike. Each statement runs AND reads
    its rows under one lock: without it, concurrent use raises ``InterfaceError`` or answers a lookup with nothing. It
    takes no other lock, so it can be used while the service lock is held and by a worker that does not hold it."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection, self._lock = connection, threading.Lock()

    def execute(self, sql: str, parameters: Any = ()) -> _Rows:
        with self._lock:
            cursor = self._connection.execute(sql, parameters)
            return _Rows(cursor.fetchall() if cursor.description is not None else [], cursor.rowcount)


class WriteError(Exception):
    """A refusal with a stable ``code``: not_found | invalid | conflict | unavailable | refused | too_many | denied."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


class GovernedWrites:
    def __init__(self, state_dir: "str | Path", writers: Mapping[str, Any], *, ttl_s: float = 86400.0,
                 clock: Callable[[], float] = time.time, authority: Any = None, retention_s: float = 7 * 86400.0,
                 single_owner: Optional[Callable[[], bool]] = None, inline_wait_s: float = 2.0,
                 authority_key_of: Callable[[str], str] = envelope_key_for_requester) -> None:
        #: behind the local gate: the tenants of the one person there, who decides for these and no other
        self.owner_tenants: Tuple[str, ...] = ()
        self._authority_key_of = authority_key_of       # where the requester's stored authority is: as the gateway names it
        self.inline_wait_s = max(0.0, float(inline_wait_s))
        self._jobs: Dict[str, threading.Thread] = {}
        self.mentions: Optional[Callable[[str, str], List[str]]] = None   # set by whoever can read the tenant's messages
        #: the person who launched the run an agent requester belongs to (a workflow run), for the line written into the application
        self.launched_by: Optional[Callable[[str], str]] = None
        #: called with the request id after a decision was recorded (outside the lock); what one raises is logged and ignored
        self.listeners: List[Callable[[str], None]] = []
        root = Path(state_dir)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        # a live mapping (``apps.ConnectedWriters``: the apps a person connects while the app runs) is kept, anything else copied
        self.writers = writers if getattr(writers, "live", False) else dict(writers)
        self.ttl_s, self.clock = float(ttl_s), clock
        self._single_owner = single_owner                        # a declared single owner can also approve
        self.retention_s = max(0.0, float(retention_s))
        self._lock = threading.RLock()
        self._ran: Dict[str, "tuple[str, Any]"] = {}              # mission id -> what the handler really did
        db = root / "requests.sqlite"
        if not db.exists():
            os.close(os.open(db, os.O_CREAT | os.O_WRONLY, 0o600))
        connection = sqlite3.connect(str(db), check_same_thread=False, isolation_level=None, timeout=30)
        connection.row_factory = sqlite3.Row
        self._db = _SerialDb(connection)
        self._db.execute("PRAGMA secure_delete=ON")              # erased inputs do not linger in free pages
        self._db.execute("""CREATE TABLE IF NOT EXISTS requests(
            id TEXT PRIMARY KEY, tenant TEXT NOT NULL, requester TEXT NOT NULL, action TEXT NOT NULL, app TEXT NOT NULL,
            idem TEXT NOT NULL, digest TEXT NOT NULL, intent TEXT NOT NULL, inputs TEXT, preview TEXT NOT NULL,
            created REAL NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL, approver TEXT, decided REAL,
            record TEXT, read_back TEXT, note TEXT, executed INTEGER, verified INTEGER, finished REAL,
            UNIQUE(tenant, requester, idem))""")
        columns = {r["name"] for r in self._db.execute("PRAGMA table_info(requests)").fetchall()}
        for column, kind in (("evidence", "TEXT"), ("attested", "TEXT"), ("heartbeat", "REAL"),   # added after the first release
                             ("proposer", "TEXT"), ("proposer_people", "TEXT")):
            if column not in columns:
                self._db.execute(f"ALTER TABLE requests ADD COLUMN {column} {kind}")
        self._db.execute("""CREATE TABLE IF NOT EXISTS refusals(
            id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL, approver TEXT NOT NULL, decision TEXT NOT NULL,
            reason TEXT NOT NULL, at REAL NOT NULL)""")                        # a decision that was attempted and refused leaves a row
        self._journal: Any = None
        self._journal_dir = root
        self.preauthorizations = Preauthorizations(self._db, self.clock)
        if authority is None:
            from agentic_os.mission.authority import authority_from_env  # noqa: PLC0415
            authority = authority_from_env()
        operator = Operator(OPERATOR, [capability(
            a.name, self._handler(a.name), provides=[self._fact(a.name)], outputs={self._fact(a.name): "s"},
            side_effecting=True, approval_required=True, permissions=[self._permission(a.app)],
            irreversible="a person removes the record in the application itself") for a in ACTIONS.values()])
        # Gated like any app: its tools are classified in tool_actions["governed-writes"], and the Operator seam asks the
        # installed permissions gate before the handler runs (denied when permissions are requested and none is installed).
        # It is served on no HTTP route.
        self.operator = operator
        registry = CapabilityRegistry()
        registry.register(operator.manifest)
        self.runtime = MissionRuntime(registry, Executor(LocalOperatorClient({OPERATOR: operator})),
                                      # require_anchor: a ledger whose checkpoint is missing is read, never written; a write must
                                      # not make a new checkpoint over it (docs/APPROVAL_STORE_RECOVERY.md)
                                      store=EventStore(str(root / "events.jsonl"), require_anchor=True), authority=authority)
        # a write runs in the authority of the agent that asked for it: its stored envelope, never one made here
        self.runtime.authority_key = lambda mission: self._authority_key_of(str(getattr(mission, "principal", "") or ""))
        # which files these are now, so that one deleted and made again while the service runs is not taken for the same record
        self._opened = approval_stores.identities([p for p in (str(db), *self._guard_paths(), *self._target_paths()) if p])
        self._presence = None                  # announces to an operator's adopt-checkpoint that this process uses the ledger
        try:
            self._presence = Presence(str(root / "events.jsonl"))
        except Exception:  # noqa: BLE001 - no lock on this platform or no temporary folder: the command then cannot tell
            pass
        try:                    # requests already waiting, made by a build that did not record that their rows exist (adopt_waiting says what this is)
            self.adopt_waiting()
        except Exception:  # noqa: BLE001  (a protection added at the start never stops the start)
            pass

    def close(self) -> None:
        """Stop announcing (the ledger is not held open between operations)."""
        p, self._presence = getattr(self, "_presence", None), None
        if p is not None:
            p.release()
        store = getattr(getattr(self, "runtime", None), "store", None)
        if store is not None and hasattr(store, "close"):
            store.close()

    def _target_paths(self) -> "tuple[str, ...]":
        """The file the installed applications are written to, when this service writes to one."""
        return (str(self._journal_dir / approval_stores.APPS),) if "apps" in self.writers else ()

    def _targets_problem(self, action: str, app: str) -> str:
        """"" while what approving this request writes to is usable, else one short line. Asked before the request is claimed: a target that
        fails after it would end the request as ``outcome_unknown`` and use up the approval, with nothing run."""
        if app == "apps" and "apps" in self.writers:
            wrong = approval_stores.target_problem(approval_stores.APPS, str(self._journal_dir / approval_stores.APPS), self._opened,
                                                   nonempty=True)
            if wrong:
                return wrong
        if ACTIONS[action].prepare is not None:                  # its context opens the journal of payment corrections
            return approval_stores.journal_problem(str(self._journal_dir / approval_stores.CORRECTIONS), self._opened,
                                                   held=self._journal is not None)
        return ""

    def _guard_paths(self) -> "tuple[str, str]":
        """The file of used single-use authorizations and the agents' authority store ("" for one that is not a file)."""
        envelopes = getattr(self.runtime.authority, "envelopes", None)
        return str(getattr(self.operator.replay_guard, "path", "") or ""), str(getattr(envelopes, "path", "") or "")

    @staticmethod
    def _fact(action: str) -> str:
        return action.replace(".", "_") + "_done"

    @staticmethod
    def _permission(app: str) -> str:
        return f"writes:{app}"

    def configured(self, app: str) -> bool:
        return app in self.writers

    def authority_refusal(self, action: str, *, requester: str, tenant: str, inputs: Optional[Mapping[str, Any]] = None) -> str:
        """"" when the requesting agent's own stored authority (mission-authority/v1: given when a person connected it or
        issued its token; scoped to its grants; expiring; revocable) covers this change right now, else why not. A person's
        approval is a second, separate condition: it does not create this authority and cannot replace it."""
        guard = self.runtime.authority
        if guard is None:
            return ("this deployment keeps no authority records, so no agent can hold authority to change anything: set "
                    "AGENTIC_OS_AUTHORITY_DB, then connect the agent again (or issue its token with --authority-db)")
        try:
            found = guard.check(self._authority_key_of(requester), tenant, Action(
                capability=action, arguments=dict(inputs or {}), risk_tier=1, side_effecting=True))
        except Exception as e:  # noqa: BLE001 - an authority store that cannot be read refuses
            return f"the authority records cannot be read ({type(e).__name__})"
        if found.verdict is Verdict.DENY:
            return {"no_authority": "this agent holds no authority here (it was never given any, or its token was issued without "
                                    "--authority-db)",
                    "revoked": "this agent's authority was revoked",
                    "expired": "this agent's authority has expired"}.get(found.rule, f"this agent's authority does not cover it: {found.reason}")
        return ""

    def authorization(self, action: str, *, requester: str, tenant: str,
                      inputs: Optional[Mapping[str, Any]] = None) -> authorization.Authorization:
        """May this requester of this tenant have this action done? Never changed by an approval."""
        spec = ACTIONS[action]
        if spec.financial and not authorization.tenant_holds_financial(tenant, spec.app):
            return authorization.Authorization(authorization.Verdict.DENIED, "missing_grant",
                                               f"{action} concerns financial data: the tenant {tenant or '(none)'} needs egress:financial "
                                               "(policy_refs in AGENTIC_OS_TENANT_LIMITS)")
        verdict = authorization.authorize(action, app=spec.app, requester=requester, tenant=tenant,
                                          someone_else_can_approve=lambda: bool(self._single_owner and self._single_owner())
                                          and reaches(self.owner_tenants or None, tenant))
        if verdict.denied:
            return verdict
        why = self.authority_refusal(action, requester=requester, tenant=tenant, inputs=inputs)
        return authorization.Authorization(authorization.Verdict.DENIED, "no_authority", why[:400]) if why else verdict

    def records_problem(self, *, verify_ledger: bool = False) -> str:
        """"" while the records this service decides from are usable, else one short line naming the file (``approval_stores.live_problem``).
        ``verify_ledger`` also reads the whole ledger from disk and checks it."""
        replay, authority = self._guard_paths()
        return approval_stores.live_problem(
            requests=str(self._journal_dir / approval_stores.REQUESTS), ledger=str(self._journal_dir / approval_stores.LEDGER),
            ledger_bytes=int(getattr(self.runtime.store, "_offset", 0)), replay=replay, authority=authority,
            verify_ledger=verify_ledger, opened=self._opened,
            listed=lambda: {str(r["id"]): str(r["state"]) for r in self._db.execute("SELECT id, state FROM requests").fetchall()})

    @property
    def state_dir(self) -> Path:
        return self._journal_dir

    @property
    def single_owner(self) -> Optional[Callable[[], bool]]:
        return self._single_owner

    def context(self, tenant: str, *, approver: str = "", evidence: Optional[Mapping[str, Any]] = None, requester: str = "") -> Any:
        """What an action with a ``prepare`` step needs besides the application: its journal and what was approved."""
        from agentic_os.governed_writes import payment_correction  # noqa: PLC0415
        with self._lock:
            if self._journal is None:
                self._journal = payment_correction.Journal(self._journal_dir, self.clock)
                self._opened.update(approval_stores.identities([str(self._journal_dir / approval_stores.CORRECTIONS)]))
        return payment_correction.Context(tenant=tenant, journal=self._journal, approver=approver, evidence=evidence, mentions=self.mentions,
                                          requester=requester, state_dir=self._journal_dir, operators=self.writers)

    def footer(self, row: Any, approved_by: str, mid: str) -> str:
        """The line every write leaves in the application: who proposed it and who approved it. A write a person launched through a workflow says
        so; it is not attributed to an external agent."""
        person = str(row["proposer"] or "")
        if not person and self.launched_by is not None:
            try:
                person = str(self.launched_by(row["requester"]) or "")
            except Exception:  # noqa: BLE001 - unknown: say only what is known
                person = ""
        if person:
            return f"Launched by {person} through a workflow and approved by {approved_by} (request {mid})"
        return f"Proposed by an external agent and approved by {approved_by} (request {mid})"

    # ── the operator: runs only with the runtime's approval marker ───────────────
    def _handler(self, name: str) -> Callable[[dict], dict]:
        action = ACTIONS[name]

        def run(inputs: dict) -> dict:
            marker = inputs.get("_approval")
            if not isinstance(marker, dict) or marker.get("approved") is not True or not marker.get("by"):
                return pending_approval(name)
            mid = str(inputs.get("_mission") or "")
            args = {k: v for k, v in inputs.items() if k in action.input_schema["properties"]}
            footer = f"Proposed by an external agent and approved by {marker['by']} (request {mid})"
            try:
                validate(args, action.input_schema)
                row = self._row(mid)
                if row is None:
                    raise NotApplied("this execution belongs to no request")
                footer = self.footer(row, str(marker["by"]), mid)
                allowed = self.authorization(name, requester=row["requester"], tenant=row["tenant"], inputs=args)
                if allowed.denied:                               # checked again at the last moment, after the approval
                    raise NotApplied(allowed.error)
                writer = self.writers.get(action.app)
                if writer is None:
                    raise NotApplied(f"{action.app} is not connected")
                if action.prepare is None:
                    outcome: Outcome = action.perform(writer, args, footer, mid)
                else:
                    outcome = action.perform(writer, args, footer, mid, self.context(
                        row["tenant"], approver=str(marker["by"]), evidence=json.loads(row["evidence"] or "null"), requester=row["requester"]))
            except SchemaError:
                self._ran[mid] = ("failed", "the inputs are not valid; nothing was changed")
                raise
            except NotApplied as e:
                self._ran[mid] = ("failed", f"{e}; nothing was changed")
                raise
            except Exception as e:                           # OutcomeUnknown, and anything we did not foresee
                why = str(e) if type(e).__name__ == "OutcomeUnknown" else type(e).__name__
                self._ran[mid] = ("outcome_unknown", f"{why}; check the application before asking again")
                raise RuntimeError(why) from None
            self._ran[mid] = ("done", outcome)
            fact = {self._fact(name): outcome.record, "verified": outcome.verified}
            if outcome.executed:
                fact["executed"] = True
            elif not outcome.verified:
                fact["executed"] = False
            return fact
        return run

    # ── proposing ────────────────────────────────────────────────────────────────
    def request(self, *, tenant: str, requester: str, action: str, inputs: Mapping[str, Any], idempotency_key: str,
                on_behalf_of: str = "") -> Dict[str, Any]:
        """``on_behalf_of``: the PERSON who proposed this through an agent acting for them (a workflow run they launched). Named, it is
        part of what is approved, and that person cannot decide the request either (separation of duties), whoever else may."""
        spec = ACTIONS.get(action)
        if spec is None:
            raise WriteError("not_found", "unknown action")
        if not requester or not idempotency_key:
            raise WriteError("invalid", "a requester and an idempotency key are required")
        args = json.loads(json.dumps(dict(inputs)))
        try:
            validate(args, spec.input_schema)
        except SchemaError as e:
            raise WriteError("invalid", str(e)) from None
        marker = reserved_marker(args)
        if marker:
            raise WriteError("invalid", f"the text {marker!r} is reserved for approval records and cannot be written through a proposal")
        if not self.configured(spec.app):
            raise WriteError("unavailable", f"{spec.app} is not connected on this deployment")
        allowed = self.authorization(action, requester=requester, tenant=tenant, inputs=args)
        if allowed.denied:                                       # nothing is created for something that cannot be done
            raise WriteError("denied", allowed.error)
        proposer = str(on_behalf_of or "").strip()[:200]
        recorded_people = None
        if proposer:                                      # who proposed it, as the people mapping in force now names them (people.snapshot)
            from agentic_os.governed_writes.people import snapshot  # noqa: PLC0415
            recorded_people = json.dumps(snapshot(proposer), sort_keys=True)
        intent = hashlib.sha256(canonical({"action": action, "inputs": args, **({"proposer": proposer} if proposer else {})})).hexdigest()
        with self._lock:
            old = self._db.execute("SELECT * FROM requests WHERE tenant=? AND requester=? AND idem=?",
                                   (tenant, requester, idempotency_key)).fetchone()
            if old is not None:
                if old["intent"] != intent:
                    raise WriteError("conflict", "this idempotency key was used for a different request")
                return {**self._view(self._fresh(old)), "replayed": True}
            waiting = self._db.execute("SELECT count(*) FROM requests WHERE tenant=? AND requester=? AND state=? AND expires>?",
                                       (tenant, requester, PENDING, self.clock())).fetchone()[0]
            if waiting >= MAX_PENDING_PER_REQUESTER:
                raise WriteError("too_many", f"{waiting} requests are already waiting for a decision")
            evidence = None
            if spec.prepare is not None:                          # refused here: nothing is left for a person to approve
                try:
                    evidence = spec.prepare(self.context(tenant, requester=requester), self.writers[spec.app], args)
                except NotApplied as e:
                    raise WriteError("refused", f"{e}"[:900]) from None
                except Exception as e:  # noqa: BLE001
                    raise WriteError("unavailable", f"the evidence could not be gathered ({type(e).__name__})") from None
            try:
                mission = self.runtime.create_mission(f"governed write: {action}", policy_refs=[self._permission(spec.app)],
                                                      inputs=dict(args), principal=requester, tenant=tenant,
                                                      selected_capability=action, bind_selected=True)
                if mission.state is not MissionState.FAILED:
                    self.runtime.run(mission.id)
            except LogIntegrityError:          # the ledger or its checkpoint cannot be used: nothing is listed for a person to decide
                wrong = self.records_problem(verify_ledger=True) or "events.jsonl cannot be written"
                raise WriteError("unavailable", f"the approval records are damaged or cannot be used: {wrong}. Nothing was requested; "
                                                f"see {approval_stores.DOC}") from None
            parked = self.runtime.repo.pending_human(mission.id)
            if not parked or mission.id in self._ran:
                raise WriteError("unavailable", "the approval gate did not open, so nothing was requested")
            digest = hashlib.sha256(canonical({"request_id": mission.id, "tenant": tenant, "requester": requester,
                                               "action": action, "inputs": args, **({"proposer": proposer} if proposer else {}),
                                               **({"evidence_sha256": hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()}
                                                  if evidence is not None else {})})).hexdigest()
            now = self.clock()
            self._db.execute(
                "INSERT INTO requests(id,tenant,requester,action,app,idem,digest,intent,inputs,preview,created,expires,state,evidence,proposer,"
                "proposer_people) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mission.id, tenant, requester, action, spec.app, idempotency_key, digest, intent, json.dumps(args),
                 ((evidence or {}).get("summary") or spec.preview(args))[:300], now, now + self.ttl_s, PENDING,
                 None if evidence is None else json.dumps(evidence), proposer or None, recorded_people))
            self._record_listed(mission.id, parked["node_id"])
        # outside the lock: a covered long action starts a job, and its worker needs the lock to finish. A request a person proposed
        # (``on_behalf_of``) is decided by another person, never by a standing preauthorization
        if not proposer:
            self._try_preauthorized(mission.id, tenant=tenant, requester=requester, action=action, args=args, evidence=evidence,
                                    digest=digest)
        with self._lock:
            return {**self._view(self._row(mission.id)), "replayed": False}

    def _record_listed(self, mid: str, node_id: str, *, adopted: bool = False) -> bool:
        """The row is committed: say so in the ledger (``approval_stores.LISTED``), so that a list that later lacks it is noticed at the next
        start. Written AFTER the row, never before, so the record cannot exist without it. A failure loses nothing but this protection (the
        request is as usable as before), and the next start's ``adopt_waiting`` tries again for a request that is still waiting."""
        try:
            self.runtime.store.append(approval_stores.LISTED, mid, {"node_id": node_id, **({"adopted": True} if adopted else {})})
            return True
        except Exception:  # noqa: BLE001  (a ledger that cannot be written fails the decision, with its own refusal)
            return False

    def adopt_waiting(self) -> int:
        """Record, for each request that is still waiting in the list and has no ``LISTED`` record (it was made by a build that wrote none, or
        its record could not be written), that its row exists. It returns how many records it wrote.

        This confers no authorization and decides nothing. It reads the list and the ledger and writes only ledger records of one kind, which
        say that a row existed: it never creates, changes or removes a row, never touches a decision, never marks anything approved, and a
        request it adopts stays waiting exactly as it was. It writes nothing unless the records are usable (the same check as before a
        decision, ledger included) AND the list and the ledger agree on every request (the comparisons of the start check), so it is never
        written on top of damage; and then only for a request whose row is in state ``pending``, whose mission is in the ledger with its
        approval gate still open and no decision recorded. Idempotent: a request with a record is not given a second one by a later run, and
        what a run did not reach (a stop, a ledger that could not be written) is reached by the next. Two services starting at the same
        moment on one folder can each write one: a second record for a request is harmless, the check reads only that one exists."""
        with self._lock:
            store = self.runtime.store
            try:
                store.refresh()
                if not int(getattr(store, "_offset", 0)) or self.records_problem(verify_ledger=True):
                    return 0
                held = {str(r["id"]): str(r["state"]) for r in self._db.execute("SELECT id, state FROM requests").fetchall()}
                events = store.all()
                if approval_stores.list_problem(held, events):          # the list and the ledger must agree on every request, not only this one
                    return 0
            except Exception:  # noqa: BLE001  (records that cannot be read are not ones to write to)
                return 0
            listed = {e.mission_id for e in events if e.type == approval_stores.LISTED}
            decided = {e.mission_id for e in events if e.type in ("ApprovalGranted", "ApprovalRejected")}
            written = 0
            for mid in (r for r, state in held.items() if state == PENDING):
                if mid in listed or mid in decided or not store.for_mission(mid):
                    continue
                parked = self.runtime.repo.pending_human(mid)
                if not parked:
                    continue
                if not self._record_listed(mid, parked["node_id"], adopted=True):
                    break                                           # the ledger cannot be written: nothing more will be
                written += 1
            return written

    def _try_preauthorized(self, mid: str, *, tenant: str, requester: str, action: str, args: Mapping[str, Any],
                           evidence: Optional[Mapping[str, Any]], digest: str) -> None:
        """Developer mode (``preauthorization``): if a person preauthorized exactly this, decide it now, through the same
        ``decide`` a person's click uses. Anything that refuses leaves the request waiting for a person."""
        if evidence and evidence.get("attestation"):             # what a person must attest to, nothing stands in for
            return
        with self._lock:
            grant = self.preauthorizations.claim(tenant=tenant, requester=requester, action=action, inputs=args, evidence=evidence)
        if grant is None:
            return
        who = f"preauthorization:{grant['id']} (granted by {grant['granted_by']})"
        try:
            # the standing decision of the signed-in person who made this preauthorization, within its limits
            done = self.decide(mid, approve=True, digest=digest, approver=who, tenant=tenant,
                               principal=principal_of_signed_in(who, tenant, method="preauthorization", preauthorized_mission=mid))
        except WriteError as e:
            with self._lock:
                self.preauthorizations.record(grant["id"], mid, f"not decided: {e.code}: {e.detail}", give_back=grant["charged"])
            return
        with self._lock:
            self.preauthorizations.record(grant["id"], mid, done["state"])

    # ── developer mode: only a person's routes call these ─────────────────────────
    def preauthorize(self, **fields: Any) -> Dict[str, Any]:
        with self._lock:
            return self.preauthorizations.create(**fields)

    # ── reading ──────────────────────────────────────────────────────────────────
    def _row(self, request_id: str) -> Optional[sqlite3.Row]:
        return self._db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()

    def _fresh(self, row: sqlite3.Row) -> sqlite3.Row:
        """Apply what time has done: a pending request lapses; a decision nobody finished has an unknown outcome."""
        now = self.clock()
        if row["state"] == PENDING and now >= row["expires"]:
            self._finish(row["id"], "expired", from_state=PENDING, note="nobody decided in time; nothing was changed")
        elif row["state"] == DECIDING and now - (row["heartbeat"] or row["decided"] or now) > (
                _STALE_BEAT_S if row["heartbeat"] else _STALE_DECIDING_S):
            self._finish(row["id"], "outcome_unknown", from_state=DECIDING,
                         note="the service stopped while performing it; check the application before asking again")
        else:
            return row
        return self._row(row["id"])

    def _finish(self, request_id: str, state: str, *, from_state: str = DECIDING, note: str = "", outcome: Optional[Outcome] = None) -> None:
        o = outcome or Outcome(False, False)
        with self._lock:
            self._db.execute("UPDATE requests SET state=?, finished=?, inputs=CASE WHEN ? THEN inputs END, note=?, record=?, read_back=?,"
                             " executed=?, verified=? WHERE id=? AND state=?",
                             (state, self.clock(), int(self.retention_s > 0), note or o.note, o.record, o.read_back,
                              None if state == "outcome_unknown" else int(o.executed), int(o.verified), request_id, from_state))

    def _erase_old(self) -> None:
        """Remove the inputs of requests that finished longer ago than the retention."""
        self._db.execute("UPDATE requests SET inputs=NULL WHERE inputs IS NOT NULL AND finished IS NOT NULL AND finished <= ?",
                         (self.clock() - self.retention_s,))

    def _view(self, row: sqlite3.Row, *, for_approver: bool = False) -> Dict[str, Any]:
        out = {"request_id": row["id"], "action": row["action"], "app": row["app"], "state": row["state"], "summary": row["preview"],
               "tenant": row["tenant"], "requested_by": row["requester"], "created_at": row["created"], "expires_at": row["expires"],
               "decided_by": row["approver"] or "", "proposed_by": row["proposer"] or "",
               "executed": None if row["executed"] is None else bool(row["executed"]),
               "verified": bool(row["verified"]), "record": row["record"] or "", "read_back": row["read_back"] or "", "note": row["note"] or ""}
        if row["state"] == PENDING:
            out["executed"] = False
        if row["state"] == DECIDING and row["heartbeat"]:       # a long action, running: this id is the job's id
            out["job"] = {"job_id": row["id"], "state": "running", "started_at": row["decided"], "heartbeat_at": row["heartbeat"]}
        if for_approver:                                       # for a person: exactly what would be, or was, written
            out["inputs"] = None if row["inputs"] is None else json.loads(row["inputs"])    # None: erased after the retention
            if row["evidence"]:                                 # kept with the decision: what the approver saw and attested to
                out["evidence"] = json.loads(row["evidence"])
                out["attested"] = row["attested"] or ""
            if row["state"] == PENDING:                        # and the digest a decision names
                allowed = self.authorization(row["action"], requester=row["requester"], tenant=row["tenant"])
                out["authorization"] = {"verdict": allowed.verdict.value, "reason": allowed.reason}
                out["digest"] = row["digest"]
        return out

    def reach(self, principal: str, tenant: Optional[str]) -> Reach:
        """Whose requests an identified person sees and decides; ``tenant`` is the one their credential is limited to, if any."""
        return tenant if tenant is not None else (self.owner_tenants or None) if principal == LOCAL_OWNER else None

    def get(self, request_id: str, *, tenant: Reach = None, requester: Optional[str] = None,
            for_approver: bool = False) -> Dict[str, Any]:
        """``tenant`` None = a deployment operator (every tenant). A request outside the filters does not exist."""
        with self._lock:
            self._erase_old()
            row = self._row(request_id)
            if row is None or not reaches(tenant, row["tenant"]) or (requester is not None and row["requester"] != requester):
                raise WriteError("not_found", "no such request")
            return self._view(self._fresh(row), for_approver=for_approver)

    def list(self, *, tenant: Reach = None, requester: Optional[str] = None, app: str = "", state: str = "",
             limit: int = 50, for_approver: bool = False) -> List[Dict[str, Any]]:
        sql, args = "SELECT * FROM requests WHERE 1=1", []
        if tenant is not None:
            args += [tenant] if isinstance(tenant, str) else tenant
            sql += f" AND tenant IN ({','.join('?' * len(args))})"
        for column, value in (("requester", requester), ("app", app or None)):
            if value is not None:
                sql += f" AND {column}=?"
                args.append(value)
        with self._lock:
            self._erase_old()
            rows = [self._fresh(r) for r in self._db.execute(sql + " ORDER BY created DESC LIMIT 500", args).fetchall()]
            return [self._view(r, for_approver=for_approver) for r in rows if not state or r["state"] == state][: max(1, min(limit, 200))]

    def record_refusal(self, request_id: str, *, approver: str, decision: str, reason: str) -> None:
        """Keep a row for a decision that was attempted and refused (the request is untouched: nothing was claimed, nothing ran)."""
        with self._lock:
            self._db.execute("INSERT INTO refusals(request_id,approver,decision,reason,at) VALUES(?,?,?,?,?)",
                             (str(request_id)[:80], str(approver)[:120], str(decision)[:20], str(reason)[:400], self.clock()))

    def refusals(self, request_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM refusals WHERE request_id=? ORDER BY id", (request_id,)).fetchall()]

    # ── deciding: a person, never the requester ──────────────────────────────────
    def decide(self, request_id: str, *, approve: bool, digest: str, approver: str, tenant: Reach = None,
               attested: bool = False, principal: Any = None) -> Dict[str, Any]:
        view = self._decide(request_id, approve=approve, digest=digest, approver=approver, tenant=tenant, attested=attested, principal=principal)
        for listener in list(self.listeners):
            try:
                listener(request_id)
            except Exception:  # noqa: BLE001 - what follows a decision never undoes or hides it
                __import__("logging").getLogger(__name__).warning("a listener of decisions failed", exc_info=True)
        return view

    def withdraw(self, request_id: str, *, tenant: str, requester: str, by: str) -> bool:
        """End a request that is still waiting, for the requester that made it (a workflow run that was cancelled): it can no longer be
        approved, and nothing was changed. False when it is no longer waiting (being decided, or decided)."""
        with self._lock:
            row = self._row(request_id)
            if row is None or row["tenant"] != tenant or row["requester"] != requester:
                raise WriteError("not_found", "no such request")
            row = self._fresh(row)
            if row["state"] != PENDING:
                return False
            # like an expiry, not a decision: nobody approved or rejected it (the ledger records decisions only)
            self._finish(request_id, "withdrawn", from_state=PENDING, note=f"{by[:120]} cancelled the workflow run; nothing was changed")
            return self._row(request_id)["state"] == "withdrawn"

    def _decide(self, request_id: str, *, approve: bool, digest: str, approver: str, tenant: Reach = None,
                attested: bool = False, principal: Any = None) -> Dict[str, Any]:
        """``principal`` is the verified identity the entry point authenticated (``mission.principal``); ``approver`` is its
        name. A name alone decides nothing: without a verified principal of that name the request is left waiting."""
        if not approver:
            raise WriteError("refused", "a decision needs an identified person")
        with self._lock:
            current = self.get(request_id, tenant=tenant)
            row = self._row(request_id)
            from agentic_os.agent_gateway.principals import approval_refusal   # noqa: PLC0415
            refusal = approval_refusal(row["requester"], approver)
            if not refusal and row["proposer"]:
                # separation of duties compares PEOPLE (governed_writes/people.py), never credential names: one person holding the operator
                # sign-in and the admin token is still the person who proposed it; a credential nobody named is not "someone else"
                # and judges it against the people named when it was proposed as well as now: a mapping changed after the proposal
                # never turns the proposer's other credential into "someone else" (people.recorded_separation_refusal)
                from agentic_os.governed_writes.people import recorded_separation_refusal  # noqa: PLC0415
                if approval_refusal(row["proposer"], approver):
                    refusal = "the person who proposed this cannot decide it: another person must (separation of duties)"
                else:
                    try:
                        recorded = json.loads(row["proposer_people"]) if row["proposer_people"] else None
                    except ValueError:
                        recorded = None
                    refusal = recorded_separation_refusal(recorded, row["proposer"], approver)
            if refusal:
                raise WriteError("refused", refusal)
            if current["state"] != PENDING:
                raise WriteError("conflict", f"this request is already {current['state']}")
            if digest != row["digest"]:
                raise WriteError("conflict", "the digest is not this request's: read it again and decide on what is shown")
            statement = (json.loads(row["evidence"]) or {}).get("attestation", "") if row["evidence"] else ""
            if approve and statement and attested is not True:
                raise WriteError("refused", f"approving this needs your attestation: {statement}")
            if approve:
                if not self.configured(row["app"]):
                    raise WriteError("unavailable", f"{row['app']} is not connected now; the request is still waiting")
                # an approval never overrides a denial: not the requester's (checked again, as things stand now) and not
                # the deciding person's own, as the Operator seam would judge this execution. The request stays waiting.
                allowed = self.authorization(row["action"], requester=row["requester"], tenant=row["tenant"],
                                             inputs=json.loads(row["inputs"]))
                if allowed.denied:
                    raise WriteError("denied", allowed.error)
                own = app_gate.operator_denial(OPERATOR, row["action"], self.operator)
                if own:
                    raise WriteError("denied", f"not_authorized (permission_denied): you may not have this performed: {own}"[:400])
            # after every other refusal (so each keeps its own reason) and before the request is claimed
            if principal is None or not self.runtime.principal_verifier().verify(principal) or getattr(principal, "id", "") != approver:
                raise WriteError("refused", "a decision needs a verified sign-in of the person deciding")
            # Preserve Projects operator/owner decisions without issuing a general approver role.
            # Only this request passed the identity, proposer, permission and digest checks above.
            if (principal.kind == "user" and "requester" not in principal.roles
                    and ((principal.id == "operator" and principal.method in ("basic-auth", "projects-sign-in"))
                         or (principal.id == "local-owner" and principal.method == "projects-sign-in")
                         or principal.method == "single-owner")):
                from agentic_os.mission.principal import default_issuer
                from agentic_os.overlays import Principal
                principal = default_issuer().issue(
                    Principal(principal.id, principal.kind, (*principal.roles, f"writes:decide:{request_id}"),
                              principal.tenant), method=principal.method)
            # last, before the request is claimed: a decision that cannot be recorded (a ledger damaged, cut, gone or read-only since the
            # start) would end the waiting request as "failed", or run it with no trustworthy record. It stays waiting instead.
            wrong = self.records_problem(verify_ledger=True)
            if not wrong:                          # the file passes; the running service's own proof is what the runtime will use
                proof = prove_integrity(self.runtime.store)
                wrong = "" if proof.ok else f"events.jsonl is refused by this running service ({proof.reason.split(';')[0][:160]})"
            if wrong:
                raise WriteError("unavailable", f"the approval records are damaged or cannot be used: {wrong}. Nothing was decided or changed; "
                                                "the request is still waiting. Quit the app and start it again to see what to do")
            if approve:
                unusable = self._targets_problem(row["action"], row["app"])
                if unusable:
                    raise WriteError("unavailable", f"{unusable}. Nothing was decided or changed; the request is still waiting. Keep the file "
                                                    f"and see {approval_stores.DOC}")
            taken = self._db.execute("UPDATE requests SET state=?, approver=?, decided=?, attested=? WHERE id=? AND state=?",
                                     (DECIDING, approver, self.clock(), statement if approve else None, request_id, PENDING)).rowcount
            if taken != 1:
                raise WriteError("conflict", "someone else is deciding this request")
            if not (approve and ACTIONS[row["action"]].background):
                self._perform(request_id, json.loads(row["inputs"]), approve=approve, principal=principal)
                return self._view(self._row(request_id))
            job = self._start_job(request_id, json.loads(row["inputs"]), principal=principal)
        job.join(self.inline_wait_s)                          # outside the lock: others read and propose while it runs
        with self._lock:
            return self._view(self._row(request_id))

    # ── long actions ─────────────────────────────────────────────────────────────
    def _start_job(self, request_id: str, args: dict, *, principal: Any) -> threading.Thread:
        """Perform a claimed request on a worker, beating while it lives. Called with the lock held."""
        self._db.execute("UPDATE requests SET heartbeat=? WHERE id=?", (self.clock(), request_id))
        ended = threading.Event()

        def beat() -> None:
            while not ended.wait(_BEAT_S):
                with self._lock:
                    self._db.execute("UPDATE requests SET heartbeat=? WHERE id=? AND state=?", (self.clock(), request_id, DECIDING))

        def work() -> None:
            try:
                self._perform(request_id, args, approve=True, principal=principal)
            except BaseException as e:  # noqa: BLE001 - a worker must never leave its job looking alive
                self._finish(request_id, "outcome_unknown", note=f"the worker stopped ({type(e).__name__}); check the application")
                raise
            finally:
                ended.set()
                self._jobs.pop(request_id, None)

        worker = threading.Thread(target=work, name=f"write-job-{request_id}", daemon=True)
        self._jobs[request_id] = worker
        threading.Thread(target=beat, name=f"write-beat-{request_id}", daemon=True).start()
        worker.start()
        return worker

    def wait_for(self, request_id: str, timeout: Optional[float] = None) -> bool:
        """Wait for this process's job for a request to end. True when it is not (or no longer) running here."""
        worker = self._jobs.get(request_id)
        if worker is not None:
            worker.join(timeout)
        return worker is None or not worker.is_alive()

    def _asked_again(self, mid: str) -> bool:
        """True when the runtime, after the last approval of this request, invalidated it and parked the same node again for a decision."""
        events = self.runtime.store.for_mission(mid)
        last = max((i for i, e in enumerate(events) if e.type == "ApprovalGranted"), default=None)
        if last is None:
            return False
        node = events[last].payload.get("node_id")
        after = [e for e in events[last + 1:] if e.payload.get("node_id") == node]
        invalidated = next((i for i, e in enumerate(after) if e.type == "ApprovalInvalidated"), None)
        return (invalidated is not None and any(e.type == "NodeParked" for e in after[invalidated + 1:])
                and not any(e.type in ("NodeDispatched", "NodeSucceeded", "NodeFailed") for e in after)
                and bool(self.runtime.repo.pending_human(mid)))

    def _perform(self, mid: str, args: dict, *, approve: bool, principal: Any) -> None:
        try:
            if mid not in self.runtime._missions:                # after a restart: the ledger, plus the inputs checked against its digest
                self.runtime.rehydrate(mid, inputs=args)
            if mid in self.runtime._reconstructed:
                # resuming a mission rebuilt from the ledger takes its own short-lived grant: the person deciding this request
                # (already checked to be allowed to decide it, for this tenant) may resume this tenant's request, and nothing else
                scope = str(self.runtime._missions[mid].tenant or "")
                self.runtime.grant_resume(mid, principal=principal, ceiling=StaticCeiling({perm(scope, "resume")}), scope=scope,
                                          action="resume")
            parked = self.runtime.repo.pending_human(mid)
        except Exception as e:  # noqa: BLE001
            self._finish(mid, "failed", note=f"the request could not be restored ({type(e).__name__}); nothing was changed by this decision")
            return
        if not parked:
            self._finish(mid, "outcome_unknown", note="the ledger shows an earlier decision on this request; check the application")
            return
        try:
            self.runtime.approve(mid, parked["node_id"], "approve" if approve else "reject", principal=principal)
        except CeilingHeld as held:
            # a full limit of the requester's envelope: the approval cannot raise it, so it was refused and nothing ran
            rule = str(held.ceiling.get("rule", "limit")).replace("_", " ")
            self._finish(mid, "failed", note=f"the runtime did not perform it ({rule} reached; an approval cannot raise it); nothing was changed")
            return
        except ApprovalError:
            self._finish(mid, "expired", note="the runtime refused the approval as out of date; nothing was changed")
            return
        except Exception as e:  # noqa: BLE001
            if mid not in self._ran:
                self._finish(mid, "outcome_unknown", note=f"the runtime stopped ({type(e).__name__}); check the application")
                return
        if not approve:
            self._finish(mid, "rejected", note="rejected; nothing was changed")
            return
        ran = self._ran.pop(mid, None)
        if ran is None and self._asked_again(mid):
            # The runtime invalidated this yes and parked the same request for a new decision. An approval left waiting by an earlier
            # version lacks the binding to target and attempt that this version records (UPGRADING, 0.8.5 to 0.8.6): it is asked again
            # rather than run. The request waits for that decision; nothing ran and nothing was changed.
            with self._lock:
                self._db.execute("UPDATE requests SET state=?, approver=NULL, decided=NULL, attested=NULL, heartbeat=NULL, note=?"
                                 " WHERE id=? AND state=?", (PENDING, ASKED_AGAIN, mid, DECIDING))
            return
        if ran is None:
            why = next((str(e.payload.get("reason") or "") for e in reversed(self.runtime.store.for_mission(mid))
                        if e.type == "ExecutionAuthorityRefused"), "")
            self._finish(mid, "failed", note=f"the runtime did not perform it ({why or 'see the mission events'}); nothing was changed")
        elif ran[0] != "done":
            self._finish(mid, ran[0], note=ran[1])
        else:
            o: Outcome = ran[1]
            state = ("executed_verified" if o.verified else "executed_unverified") if o.executed else ("no_change" if o.verified else "previewed")
            self._finish(mid, state, outcome=o)


__all__ = ["GovernedWrites", "WriteError", "FINAL", "PENDING", "ACTIONS", "APP_GRANTS"]
