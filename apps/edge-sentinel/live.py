"""Live wiring — connect the running SOC app (World A) to the Security Intelligence Core (World B).

Until now the typed case spine (evidence → observation → finding → approval-gated action → decision →
receipt → replay) existed and was unit-tested, but nothing on the HTTP surface ever built a case from a
real alert. This module is the seam that makes it real:

  * :func:`sync_cases` pulls the SAME live CrowdSec alerts the dashboard already reads (``core.fetch_alerts``)
    and ingests each into a process-wide :class:`CaseStore` via the tested :func:`incident.ingest_crowdsec_alert`.
    Ingestion is content-addressed and idempotent, so re-syncing never duplicates a case.
  * :func:`case_summaries` / :func:`case_detail` expose the real cases (never a canned scenario); detail
    re-proves the replay invariant from the stored immutable evidence.
  * :func:`respond` runs the governed response loop through the REAL Mission Runtime operator
    (``response.propose_response`` / ``execute_response`` / ``verify_response``) and records the trail with the
    tested :func:`incident.record_response`. Governance is the gate: a block only executes on an approved
    decision, the receipt is distinct from verification, and a rejection never touches the edge.

The operator/response path is imported lazily so the module stays importable (sync/summaries/detail still
work) even when ``agentic_os`` is not installed — the same standalone guarantee the app already makes.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Callable

from . import core
from . import history_store
from . import statefile
from .case_store import CaseStore
from .evidence import ActionReceipt, ActionRequest, ActionState, CaseStatus, SecurityDecision
from . import agent_events as _agent_events
from . import manual_cases
from .authorization import AuthorizationContext, deployment_authorization
from .incident import ingest_crowdsec_alert, replay_case


class ExecutionError(Exception):
    """Raised when a decision or execution is requested for an action in the wrong state."""
    code = "conflict"


class StaleApproval(ExecutionError):
    """The digest the approval was made against is not the action's digest any more: the approval is void."""
    code = "stale_approval"


class TwoPersonRequired(ExecutionError):
    """SENTINEL_REQUIRE_TWO_PERSON=1: the person who approved an action may not be the one who executes it."""
    code = "two_person_required"


_SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}

_STORE: CaseStore | None = None


def store() -> CaseStore:
    """The process-wide case store. In-memory + append-only today; a durable Mission Event Store backend
    slots in behind the same interface later (see case_store docstring)."""
    global _STORE
    if _STORE is None:
        _STORE = CaseStore()
    return _STORE


def reset_store() -> CaseStore:
    """Test hook: drop the process store (and in-memory attempt counters)."""
    global _STORE
    _ATTEMPTS.clear()
    _INFLIGHT.clear()
    history_store.reset()
    _STORE = CaseStore()
    return _STORE


SYNC_INTERVAL_ENV = "SENTINEL_SYNC_INTERVAL_S"
DEFAULT_SYNC_INTERVAL_S = 15.0
_LAST_SYNC = {"at": 0.0}
_LOOP: dict = {"thread": None, "stop": None}


def last_sync_at() -> float:
    """Unix time of the last completed ingestion (0.0: none yet). Reads report it; they never cause one."""
    return _LAST_SYNC["at"]


def sync_interval() -> float:
    try:
        return max(0.0, float(os.environ.get(SYNC_INTERVAL_ENV, DEFAULT_SYNC_INTERVAL_S)))
    except ValueError:
        return DEFAULT_SYNC_INTERVAL_S


def start_sync_loop(interval: float | None = None) -> bool:
    """Ingest the core's alerts on a timer, so that READING cases never has to. Returns False when the loop is off (interval 0) or running."""
    every = sync_interval() if interval is None else float(interval)
    if every <= 0 or (_LOOP["thread"] is not None and _LOOP["thread"].is_alive()):
        return False
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            try:
                sync_cases()
            except Exception:
                pass
            try:
                from . import runtime_consumer
                runtime_consumer.sync()
            except Exception:  # noqa: BLE001 — a failed tick is retried on the next one
                pass
            stop.wait(every)

    t = threading.Thread(target=run, name="sentinel-case-sync", daemon=True)
    _LOOP["thread"], _LOOP["stop"] = t, stop
    t.start()
    return True


def stop_sync_loop() -> None:
    if _LOOP["stop"] is not None:
        _LOOP["stop"].set()
    t = _LOOP["thread"]
    if t is not None:
        t.join(timeout=5)
    _LOOP["thread"] = _LOOP["stop"] = None


def sync_cases(st: CaseStore | None = None, *, alerts_fn: Callable[[], list[dict]] | None = None,
               authorization: AuthorizationContext | None = None) -> list[str]:
    """Ingest the current live CrowdSec alerts into cases. Idempotent: returns the case ids touched.
    Degrades to [] (never raises, never fabricates) when the core is unreachable.

    The operator's authorization context is resolved ONCE per sync and passed to every alert, so one refresh
    cannot adjudicate half its alerts under one inventory and half under another (an edit landing mid-sync
    would produce exactly that, and the ids it wrote would not replay). An empty context — unset, unreadable
    or invalid configuration — is the same thing a deployment had before this existed: nothing stood down."""
    st = st or store()
    _rehydrate_manual(st)
    fn = alerts_fn or core.fetch_alerts
    try:
        alerts = fn() or []
    except Exception:  # noqa: BLE001 — offline core → no cases, not a crash
        alerts = []
    ctx = authorization if authorization is not None else deployment_authorization()
    ids: list[str] = []
    for alert in alerts:
        try:
            case = ingest_crowdsec_alert(st, alert, authorization=ctx)
            ids.append(case.case_id)
        except Exception:  # noqa: BLE001 — one malformed alert never sinks the sync
            continue
    try:
        _apply_state(st)
    except statefile.StateUnavailable:
        pass                    # decide/execute re-check and refuse; listing still works
    try:
        history_store.get().sync_store(st, attempts=_ATTEMPTS)
    except history_store.StoreUnavailable:
        pass                    # the read model is behind; decisions and executions re-check the store and refuse
    _LAST_SYNC["at"] = time.time()
    return ids


def _rehydrate_manual(st: CaseStore) -> None:
    """Manual and agent-event cases have no CrowdSec alert to be derived from: rebuild them from their stored evidence (idempotent)."""
    try:
        hs = history_store.get()
        for row in hs.rows("SELECT content, source FROM evidence WHERE kind = 'manual_request'"):
            manual_cases.ingest(st, json.loads(row["content"]))
        for row in hs.rows("SELECT content, acquired_at FROM evidence WHERE kind = 'agent_event'"):
            _agent_events.ingest_agent_event(st, json.loads(row["content"]), min_severity="info", acquired_at=row["acquired_at"])
        # A finding case that a person closed on a passed re-test stays closed: the resolution record is evidence too, and it is applied
        # again on top of the rebuilt case (without it a restart would put the case back under investigation).
        from .evidence import CaseStatus, EvidenceArtifact
        for row in hs.rows("SELECT content, source FROM evidence WHERE kind = 'case_resolution'"):
            doc = json.loads(row["content"])
            case = st.cases.get(str(doc.get("case_id", "")))
            if case is None:
                continue
            ev = st.put_evidence(EvidenceArtifact.of_raw("case_resolution", row["source"], row["content"]), row["content"])
            if ev.artifact_id not in case.evidence_refs:
                case.evidence_refs = tuple(case.evidence_refs) + (ev.artifact_id,)
            case.status = CaseStatus.RESOLVED
            case.closure = str(doc.get("resolved_at") or "")   # empty for a record written before the time was kept: not known, never invented
    except (history_store.StoreUnavailable, ValueError, KeyError):
        pass


AGENT_EVENT_FIELDS = {"kind": 80, "severity": 12, "subject": 200, "source": 120, "detail": 500, "tenant": 80}


def ingest_agent_event(event: dict, *, actor: str, via: str, min_severity: str = "medium", st: CaseStore | None = None) -> dict:
    """One agent-runtime event (the sentinel feed shape) becomes an INVESTIGATING case with the raw event as immutable evidence. A SIGNAL:
    no action is proposed and nothing is blocked. Events below `min_severity` open nothing. Validated: known fields only, bounded lengths."""
    st = st or store()
    clean: dict = {}
    for k, v in (event or {}).items():
        if k == "ts":
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not (0 < v < 4102444800):
                raise ValueError("ts must be a unix timestamp in seconds")
            clean[k] = float(v)
        elif k in AGENT_EVENT_FIELDS:
            if not isinstance(v, str) or len(v) > AGENT_EVENT_FIELDS[k]:
                raise ValueError(f"{k} must be a string of at most {AGENT_EVENT_FIELDS[k]} characters")
            clean[k] = v
        else:
            raise ValueError(f"unknown field '{k}'")
    if not clean.get("kind") or clean.get("severity") not in ("info", "low", "medium", "high", "critical"):
        raise ValueError("kind and a severity of info, low, medium, high or critical are required")
    with _LOCK:
        _check_state_ok()
        case = _agent_events.ingest_agent_event(st, clean, min_severity=min_severity)
        if case is None:
            return {"case_id": None, "reason": "below_min_severity", "min_severity": min_severity}
        try:
            hs = history_store.get()
            with hs.transaction():
                hs.sync_store(st, attempts=_ATTEMPTS)
                hs.append("case.agent_event", case_id=case.case_id, actor_user=actor, via=via, detail={"kind": clean["kind"], "severity": clean["severity"]})
        except history_store.StoreUnavailable as e:
            raise ExecutionError(f"event not recorded: the history store could not be written ({e})") from None
        return {"case_id": case.case_id, "status": case.status.value, "severity": case.severity.value, "title": case.title}


# ── closing a quality-finding case on a verified re-test ─────────────────────────────────────────────────────────────────────────────
#: A case opened from a `qa.finding` event is a signal with no action. It is closed by ONE thing: a person's decision that carries the record
#: of a re-test which passed. The record is kept as content-addressed evidence on the case.
QA_FINDING_KIND = "qa.finding"
RESOLUTION_FIELDS = {"kind": 40, "run_id": 80, "outcome": 40, "manifest_digest": 80, "finding_run_id": 80, "profile": 80, "target_id": 80, "note": 300}
RESOLUTION_REQUIRED = ("kind", "run_id", "outcome", "manifest_digest", "finding_run_id")
RETEST_PASSED = ("VERIFIED", "CORROBORATED")


class NotResolvable(ExecutionError):
    """The case cannot be closed this way, or the re-test record does not show a pass."""
    code = "not_resolvable"


def clean_resolution(evidence) -> dict:
    """Known string fields only, bounded. Raises ValueError with what is wrong."""
    if not isinstance(evidence, dict):
        raise ValueError("evidence must be an object")
    clean: dict = {}
    for k, v in evidence.items():
        if k not in RESOLUTION_FIELDS:
            raise ValueError(f"unknown field '{k}'")
        if not isinstance(v, str) or not v.strip() or len(v) > RESOLUTION_FIELDS[k]:
            raise ValueError(f"{k} must be a non-empty string of at most {RESOLUTION_FIELDS[k]} characters")
        clean[k] = v
    missing = [k for k in RESOLUTION_REQUIRED if k not in clean]
    if missing:
        raise ValueError("missing: " + ", ".join(missing))
    if clean["kind"] != "qa.retest":
        raise ValueError("kind must be qa.retest")
    return clean


def resolution_digest(case_id: str, evidence: dict) -> str:
    """What a resolution approval is bound to: the case and the exact re-test record."""
    from .evidence import canonical_json, sha256_hex
    return sha256_hex(canonical_json({"case_id": case_id, "evidence": evidence}))


def finding_run_of(case_id: str, st: CaseStore | None = None) -> str:
    """The QA run a `qa.finding` case was opened for ("" when the case is not one): the event's subject is `qa-run:<run id>`."""
    st = st or store()
    case = st.cases.get(case_id)
    if case is None:
        raise KeyError(case_id)
    for oid in case.observation_refs:
        o = st.observations.get(oid)
        f = getattr(o, "normalized_fields", None) or {}
        if f.get("kind") == QA_FINDING_KIND and str(f.get("subject", "")).startswith("qa-run:"):
            return str(f["subject"])[len("qa-run:"):]
    return ""


def resolve_finding_case(case_id: str, evidence: dict, *, actor: str, via: str, st: CaseStore | None = None) -> dict:
    """Close a `qa.finding` case on a passed re-test. The re-test record becomes evidence on the case and the status becomes RESOLVED.
    Refused (nothing recorded) when the case is not an open quality finding, when the record names another finding run, when the re-test
    is the finding run itself, or when its outcome is not a pass."""
    from .evidence import CaseStatus, CaseType, EvidenceArtifact, canonical_json
    st = st or store()
    clean = clean_resolution(evidence)
    with _LOCK:
        _check_state_ok()
        case = st.cases.get(case_id)
        if case is None:
            raise KeyError(case_id)
        origin = finding_run_of(case_id, st)
        if case.case_type is not CaseType.AI_SECURITY or not origin:
            raise NotResolvable("this case was not opened from a quality finding; it cannot be closed with a re-test")
        if case.status is not CaseStatus.INVESTIGATING:
            raise NotResolvable(f"the case is {case.status.value}, not under investigation")
        if clean["finding_run_id"] != origin:
            raise NotResolvable("the re-test record names a different finding run than the one this case was opened for")
        if clean["run_id"] == origin:
            raise NotResolvable("the re-test must be a new run, not the run that produced the finding")
        if clean["outcome"] not in RETEST_PASSED:
            raise NotResolvable(f"the re-test ended {clean['outcome']}; a case is closed only on a re-test that passed")
        from .evidence import _now
        resolved_at = _now()                                  # part of the record, so the closing time survives a restart with the case
        raw = canonical_json({"case_id": case_id, "evidence": clean, "resolved_by": actor, "via": via, "resolved_at": resolved_at})
        source = "directory-qa" if via == "corrective" else "redevops-qa"
        ev = st.put_evidence(EvidenceArtifact.of_raw("case_resolution", source, raw), raw)
        before_refs, before_status, before_closure = case.evidence_refs, case.status, case.closure
        case.evidence_refs = tuple(case.evidence_refs) + (ev.artifact_id,)
        case.status = CaseStatus.RESOLVED
        case.closure = resolved_at
        try:
            hs = history_store.get()
            with hs.transaction():
                hs.sync_store(st, attempts=_ATTEMPTS)
                hs.append("case.resolved", case_id=case_id, actor_user=actor, via=via,
                          detail={"retest_run": clean["run_id"], "outcome": clean["outcome"], "evidence": ev.artifact_id})
        except history_store.StoreUnavailable as e:
            case.evidence_refs, case.status, case.closure = before_refs, before_status, before_closure
            raise ExecutionError(f"resolution not recorded: the history store could not be written ({e})") from None
        return {"case_id": case_id, "status": case.status.value, "evidence_id": ev.artifact_id, "retest_run": clean["run_id"], "resolved_at": resolved_at}


def stage_manual(kind: str, ip: str, *, reason: str, duration: str, actor: str, via: str, st: CaseStore | None = None) -> dict:
    """Open a case that proposes `sentinel.block_ip` / `sentinel.unblock_ip` for an address. Validated like any ban target; nothing is
    executed: the action waits for a human decision. Returns the case summary and the action."""
    from . import ipguard
    st = st or store()
    if kind not in manual_cases.KINDS:
        raise ValueError("type must be manual_block or manual_unblock")
    if kind == "block":
        target, dur, why, refusal = core.preflight_block({"ip": ip, "duration": duration or None, "reason": reason})
        if refusal:
            raise ValueError(refusal.get("error") or "refused")
        ip, duration, reason = target.value, dur, why
    else:
        parsed = core._parse_ip(ip)
        if parsed is None:
            raise ValueError("invalid 'ip': must be a single IPv4/IPv6 address")
        ip, duration, reason = parsed, "", ipguard.clean_reason(reason)
    with _LOCK:
        _check_state_ok()
        rec = manual_cases.request_record(kind, ip, reason=reason, duration=duration, by=actor, at=history_store.now_iso())
        case = manual_cases.ingest(st, rec)
        try:
            hs = history_store.get()
            with hs.transaction():
                hs.sync_store(st, attempts=_ATTEMPTS)
                hs.append("case.manual", case_id=case.case_id, actor_user=actor, via=via, detail={"kind": kind, "ip": ip})
        except history_store.StoreUnavailable as e:
            st.cases.pop(case.case_id, None)
            raise ExecutionError(f"case not recorded: the history store could not be written ({e})") from None
        rid = case.action_refs[0]
        return {"case_id": case.case_id, "request_id": rid, "state": st.actions[rid].state.value, "digest": digest_of(st.actions[rid])}


def _open_action(st: CaseStore, case) -> dict | None:
    """The action still in the operator's hands: AWAITING_APPROVAL (needs a demo approve) or APPROVED
    (approved, awaiting the authenticated execution step). Drives which buttons the case panel shows."""
    for rid in case.action_refs:
        a = st.actions.get(rid)
        if a is not None and a.state in (ActionState.AWAITING_APPROVAL, ActionState.APPROVED, ActionState.FAILED):
            return {"request_id": rid, "capability": a.capability,
                    "parameters": dict(a.parameters), "state": a.state.value}
    return None


def state_health() -> dict:
    """For /health: is the durable case state usable?"""
    return statefile.health()


def case_summaries(st: CaseStore | None = None) -> list[dict]:
    """One row per real case, worst severity first. Each row is a replayable SecurityCase, not a literal."""
    st = st or store()
    rows: list[dict] = []
    for c in st.cases.values():
        rows.append({
            "case_id": c.case_id,
            "case_type": c.case_type.value,
            "severity": c.severity.value,
            "status": c.status.value,
            "title": c.title,
            "created_at": c.created_at,
            "resolved_at": c.closure or None,                 # when a person closed it on a verified re-test; None while open, or for a case closed before 0.6.7
            "counts": {
                "evidence": len(c.evidence_refs),
                "findings": len(c.finding_refs),
                "actions": len(c.action_refs),
                "decisions": len(c.decision_refs),
            },
            "open_action": _open_action(st, c),
        })
    rows.sort(key=lambda r: (_SEVERITY_ORDER.get(r["severity"], 9), r["created_at"]), reverse=False)
    rows.sort(key=lambda r: _SEVERITY_ORDER.get(r["severity"], 9))
    return rows


def _replay_proof(st: CaseStore, case) -> dict:
    """Re-prove the replay invariant: re-ingest the case's own stored raw evidence into a fresh store and
    confirm the content-addressed case id is identical. The narrative can change; the evidence-derived id can't."""
    for eid in case.evidence_refs:
        ev = st.evidence.get(eid)
        if ev is None or ev.kind not in ("crowdsec_alert", "manual_request", "agent_event"):
            continue
        raw = st.get_raw(ev)
        if raw is None:
            continue
        try:
            doc = json.loads(raw)
        except Exception:  # noqa: BLE001
            return {"deterministic": False, "detail": "raw evidence is not replayable JSON"}
        if ev.kind == "crowdsec_alert":
            proof = replay_case(st, doc)
            return {"deterministic": proof["case_id"] == case.case_id, "case_id": proof["case_id"]}
        fresh = CaseStore()
        again = (manual_cases.ingest(fresh, doc) if ev.kind == "manual_request"
                 else _agent_events.ingest_agent_event(fresh, doc, min_severity="info", acquired_at=ev.acquired_at))
        return {"deterministic": again is not None and again.case_id == case.case_id, "case_id": again.case_id if again else ""}
    return {"deterministic": False, "detail": "no replayable evidence on this case"}


def case_detail(case_id: str, st: CaseStore | None = None) -> dict | None:
    """The full resolved bundle a case/evidence view reads, plus the replay proof."""
    st = st or store()
    if case_id not in st.cases:
        return None
    bundle = st.case_bundle(case_id)
    bundle["replay"] = _replay_proof(st, st.cases[case_id])
    return bundle


_LOCK = threading.RLock()
_INFLIGHT: set = set()                    # request ids whose ban is executing right now (the claim)
_ATTEMPTS: dict = {}                      # request_id -> {"n": attempts, "last": epoch seconds}
_NOW = time.time                          # injectable clock (tests)
MAX_ATTEMPTS = 5


def _resolve(st: CaseStore, case_id: str, request_id: str):
    """Case + action for a request, requiring that the case actually owns the action (KeyError -> 404)."""
    case = st.cases[case_id]
    if request_id not in case.action_refs:
        raise KeyError(request_id)
    return case, st.actions[request_id]


def _set_state(st: CaseStore, req: ActionRequest, state: ActionState) -> None:
    st.put_action(ActionRequest(capability=req.capability, parameters=req.parameters,
                                finding_refs=req.finding_refs, evidence_refs=req.evidence_refs,
                                approval_required=req.approval_required, created_at=req.created_at, state=state))


def _persist(st: CaseStore) -> None:
    """Write every action that has left AWAITING_APPROVAL (state, attempts) with its decisions, receipts and the
    owning cases' status to the state file, merged over what is stored. Raises StateUnavailable."""
    if not statefile.directory():
        return
    data = statefile.load() or statefile.empty()
    for rid, a in st.actions.items():
        if a.state != ActionState.AWAITING_APPROVAL:
            data["actions"][rid] = {"state": a.state.value, "attempts": dict(_ATTEMPTS.get(rid, {"n": 0, "last": 0}))}
    for cid, c in st.cases.items():
        if any(r in data["actions"] for r in c.action_refs):
            data["cases"][cid] = {"status": c.status.value, "decision_refs": list(c.decision_refs)}
            for did in c.decision_refs:
                d = st.decisions.get(did)
                if d is not None:
                    data["decisions"][did] = {"request_id": d.request_id, "actor": d.actor,
                                              "approved": d.approved, "rationale": d.rationale, "at": d.at}
    for r in st.receipts.values():
        if r.request_id in data["actions"]:
            data["receipts"][r.receipt_id] = {"request_id": r.request_id, "decision_id": r.decision_id,
                                              "status": r.status, "external_ref": r.external_ref,
                                              "error": r.error, "at": r.at}
    statefile.save(data)


def _apply_state(st: CaseStore) -> None:
    """Overlay the stored state onto freshly ingested cases so a restart keeps terminal states. Raises
    StateUnavailable when the file is unreadable."""
    data = statefile.load()
    if not data:
        return
    for did, d in data["decisions"].items():
        if did not in st.decisions:
            st.decisions[did] = SecurityDecision(request_id=d["request_id"], actor=d["actor"],
                                                 approved=bool(d["approved"]), rationale=d.get("rationale", ""),
                                                 at=d.get("at", ""))
    for rid, meta in data["actions"].items():
        a = st.actions.get(rid)
        if a is None:
            continue
        want = ActionState(meta["state"])
        if a.state != want:
            _set_state(st, a, want)
        _ATTEMPTS[rid] = dict(meta.get("attempts") or {"n": 0, "last": 0})
    for cid, meta in data["cases"].items():
        c = st.cases.get(cid)
        if c is not None:
            c.status = CaseStatus(meta["status"])
            c.decision_refs = tuple(meta["decision_refs"])
    for rcid, r in data["receipts"].items():
        if r.get("request_id") in st.actions and rcid not in st.receipts:
            st.receipts[rcid] = ActionReceipt(request_id=r["request_id"], decision_id=r.get("decision_id", ""),
                                              status=r.get("status", ""), external_ref=r.get("external_ref", ""),
                                              error=r.get("error", ""), at=r.get("at", ""))


def _check_state_ok() -> None:
    """Refuse to decide or execute when the configured state file or the history store is unreadable."""
    try:
        statefile.load()
        history_store.get().health().get("ok") or (_ for _ in ()).throw(history_store.StoreUnavailable("history store not usable"))
    except (statefile.StateUnavailable, history_store.StoreUnavailable) as e:
        raise ExecutionError(f"case state store unavailable ({e}); refusing") from None


def digest_of(req: ActionRequest) -> str:
    return history_store.action_digest(req.capability, req.parameters, req.finding_refs, req.evidence_refs)


def _check_digest(req: ActionRequest, digest: "str | None") -> None:
    if digest is not None and digest != digest_of(req):
        raise StaleApproval("the action changed after it was shown to you; its digest no longer matches, so this approval is void: reload and decide again")


def _exhausted(rid: str) -> bool:
    return _ATTEMPTS.get(rid, {"n": 0})["n"] >= MAX_ATTEMPTS


def _check_decidable(req: ActionRequest, approved: bool) -> None:
    if req.request_id in _INFLIGHT:
        raise ExecutionError(f"action {req.request_id} is executing right now; it cannot be changed")
    s = req.state
    ok = (s == ActionState.AWAITING_APPROVAL
          or (not approved and s == ActionState.APPROVED)                       # withdraw a staged approval
          or (s == ActionState.FAILED and _exhausted(req.request_id)))          # retries used up: re-approve or give up
    if not ok:
        raise ExecutionError(f"action {req.request_id} is {s.value}; a decision is accepted only from "
                             "AWAITING_APPROVAL (reject also from APPROVED, either after exhausted retries)")


def preview_decide(case_id: str, request_id: str, *, approved: bool, st: CaseStore | None = None) -> dict:
    """What an unauthenticated visitor gets: the same validation as a real decision, and a SIMULATED result.
    Nothing is recorded or persisted."""
    st = st or store()
    with _LOCK:
        case, req = _resolve(st, case_id, request_id)
        _check_decidable(req, approved)
        return {"approved": bool(approved), "awaiting_execution": False, "simulated": True,
                "case_status": case.status.value,
                "note": "simulated: sign in as the operator to record a real decision"}


def decide(case_id: str, request_id: str, *, approved: bool, actor: str, st: CaseStore | None = None,
           via: str = "legacy", role: str = "", external_actor: str = "", digest: "str | None" = None, rationale: str = "") -> dict:
    """Record a real decision (the HTTP layer calls this only for an authenticated operator). NO edge effect.

    The request must belong to the case. Approve is accepted from AWAITING_APPROVAL (or FAILED once retries are
    exhausted, which resets the attempt budget); reject also withdraws a staged APPROVED action. EXECUTED and
    REJECTED are final, and an action that is executing right now cannot be changed. Reject -> REJECTED,
    approve -> APPROVED (execution is a separate step). State is persisted first-class: if it cannot be saved
    the decision is rolled back. KeyError -> 404, ExecutionError -> 409."""
    st = st or store()
    with _LOCK:
        case, req = _resolve(st, case_id, request_id)
        _check_digest(req, digest)
        _check_decidable(req, approved)
        _check_state_ok()
        actor = (actor or "").strip() or "anonymous"
        prev = (req, case.status, case.decision_refs, dict(_ATTEMPTS.get(request_id, {"n": 0, "last": 0})))
        withdrawn = req.state == ActionState.APPROVED
        if req.state == ActionState.FAILED:
            _ATTEMPTS[request_id] = {"n": 0, "last": 0}
        decision = st.put_decision(SecurityDecision(
            request_id=request_id, actor=actor, approved=bool(approved),
            rationale=((rationale or "").strip()[:200] or ("approved (staged for authenticated execution)" if approved
                       else ("withdrawn" if withdrawn else "rejected")))))
        case.decision_refs = tuple(dict.fromkeys(case.decision_refs + (decision.decision_id,)))
        _set_state(st, req, ActionState.APPROVED if approved else ActionState.REJECTED)
        if not approved:
            case.status = CaseStatus.INVESTIGATING
        st.put_case(case)
        try:
            _persist(st)
            hs = history_store.get()
            with hs.transaction():
                hs.sync_store(st, attempts=_ATTEMPTS)
                hs.record_decision(decision.to_dict(), case_id=case_id, actor_role=role, via=via, external_actor=external_actor)
        except (statefile.StateUnavailable, history_store.StoreUnavailable) as e:        # memory must never run ahead of the durable record
            st.actions[request_id] = prev[0]
            case.status, case.decision_refs = prev[1], prev[2]
            st.decisions.pop(decision.decision_id, None)
            _ATTEMPTS[request_id] = prev[3]
            raise ExecutionError(f"decision not recorded: state could not be saved ({e})") from None
        return {"approved": bool(approved), "awaiting_execution": bool(approved), "decision": decision.to_dict(),
                "case_status": case.status.value}


def _approving_decision(st: CaseStore, case, request_id: str):
    """The newest recorded approved decision for exactly this request on this case (None if never approved)."""
    for did in reversed(case.decision_refs):
        d = st.decisions.get(did)
        if d is not None and d.approved and d.request_id == request_id:
            return d
    return None


def execute(case_id: str, request_id: str, *, actor: str, st: CaseStore | None = None,
            operator=None, enabled: bool | None = None, via: str = "legacy", role: str = "", digest: "str | None" = None) -> dict:
    """The AUTHENTICATED execution step. Call only from the auth-gated endpoint.

    Allowed from APPROVED, or from FAILED (a retry: at most MAX_ATTEMPTS, exponential backoff of 5s doubling to a
    300s cap), and only with a recorded approving decision on this case. EXECUTED is final. The check and the
    claim happen under one lock, so concurrent calls run the ban once. The recorded decision is what the governed
    response runs against. Dry-run unless SENTINEL_BLOCK_ENABLED. Before the edge is touched the attempt is saved
    (as FAILED, i.e. retryable); if that fails nothing is executed."""
    st = st or store()
    if enabled is None:
        from .auth import block_enabled
        enabled = block_enabled()
    if enabled:
        # Audit item P4: with the fixture core installed, a real kick-off is refused here — before the
        # action is marked FAILED and persisted below in _execute_claimed. Refusing at `core` alone still
        # stopped the ban, but left the case showing "last attempt failed · retry", which misreports a
        # policy decision as an outage. Dry run (enabled False) is unaffected: it touches nothing.
        from . import fixture_mode
        fixture_mode.refuse_if_enabled("execute")
    with _LOCK:
        case, req = _resolve(st, case_id, request_id)
        _check_digest(req, digest)
        if req.state not in (ActionState.APPROVED, ActionState.FAILED):
            raise ExecutionError(f"action {request_id} is {req.state.value}, not APPROVED - approve it first")
        _check_state_ok()
        recorded = _approving_decision(st, case, request_id)
        if recorded is None:
            raise ExecutionError(f"action {request_id} has no recorded approving decision on this case")
        if two_person_required() and via != "legacy" and recorded.actor == actor:
            raise TwoPersonRequired(f"two-person rule: {actor} approved this action and may not also execute it")
        if request_id in _INFLIGHT:
            raise ExecutionError(f"action {request_id} is already executing")
        if enabled and req.state == ActionState.FAILED:
            att = _ATTEMPTS.get(request_id, {"n": 0, "last": 0})
            if att["n"] >= MAX_ATTEMPTS:
                raise ExecutionError(f"action {request_id} failed {att['n']} times; an operator re-approval is needed")
            wait = min(300.0, 5.0 * 2 ** max(0, att["n"] - 1)) - (_NOW() - att["last"])
            if wait > 0:
                raise ExecutionError(f"action {request_id} failed recently; retry in {int(wait) + 1}s")
        if not enabled:
            receipt = st.put_receipt(ActionReceipt(
                request_id=request_id, decision_id=recorded.decision_id, status="DRY_RUN", external_ref="dry-run",
                error="Dry run: nothing was blocked (SENTINEL_BLOCK_ENABLED not set; edge not touched)"))
            vfy = {"state": "dry_run", "detail": "dry run: the edge was not touched, so there is nothing to read back", "at": history_store.now_iso()}
            try:
                history_store.get().record_receipt(receipt.to_dict(), case_id=case_id, actor_user=actor, via=via, dry_run=True, verification=vfy)
            except history_store.StoreUnavailable:
                pass
            return {"executed": False, "dry_run": True, "summary": "Dry run: nothing was blocked.", "receipt": receipt.to_dict(),
                    "verification": None, "verification_record": vfy, "case_status": case.status.value}
        _INFLIGHT.add(request_id)
    try:
        return _execute_claimed(st, case, req, recorded, operator=operator, actor=actor, via=via, role=role)
    finally:
        with _LOCK:
            _INFLIGHT.discard(request_id)


def execute_for_runtime(capability: str, inputs: dict, marker: dict, *, st: CaseStore | None = None) -> dict:
    """The Mission Runtime's approved `sentinel.block_ip` / `sentinel.unblock_ip`, through the SAME case, decision, receipt and read-back
    functions the browser UI uses (standalone profile only). Returns the capability's result dict: `ip_blocked` / `ip_unblocked` is the
    READ-BACK result, never the status of the write."""
    st = st or store()
    kind = "block" if capability == "sentinel.block_ip" else "unblock"
    ip = str(inputs.get("ip") or "").strip()
    by = str((marker or {}).get("by") or (marker or {}).get("actor") or "runtime")[:80]
    actor = f"runtime:{by}"
    out_key = "ip_blocked" if kind == "block" else "ip_unblocked"
    sync_cases(st)
    rid = cid = None
    for r, a in st.actions.items():
        if a.capability == capability and a.parameters.get("ip") == ip and a.state in (ActionState.AWAITING_APPROVAL, ActionState.APPROVED, ActionState.FAILED):
            rid = r
            cid = next((c.case_id for c in st.cases.values() if r in c.action_refs), None)
            break
    try:
        if rid is None:
            staged = stage_manual(kind, ip, reason=str(inputs.get("reason") or "requested by the Mission Runtime"), duration=str(inputs.get("duration") or ""),
                                  actor=actor, via="runtime", st=st)
            cid, rid = staged["case_id"], staged["request_id"]
        decide(cid, rid, approved=True, actor=actor, via="runtime", external_actor=by, digest=digest_of(st.actions[rid]))
        res = execute(cid, rid, actor=actor, via="runtime", enabled=True, st=st)
    except (ValueError, KeyError, ExecutionError) as e:
        return {"status": "error", "error": str(e), out_key: False}
    v = res.get("verification_record") or {}
    verified = v.get("state") == "verified"
    return {"status": "done" if verified else "error", out_key: verified, "request_id": rid, "case_id": cid, "receipt_id": res["receipt"]["receipt_id"],
            "verification": v, **({} if verified else {"error": res["receipt"].get("error") or v.get("detail") or "not verified"})}


def stage_for_runtime(capability: str, inputs: dict) -> dict:
    """An UNAPPROVED runtime call only stages: the proposal appears in the approval queue as AWAITING_APPROVAL. Never raises."""
    try:
        kind = "block" if capability == "sentinel.block_ip" else "unblock"
        staged = stage_manual(kind, str(inputs.get("ip") or ""), reason=str(inputs.get("reason") or "requested by the Mission Runtime"),
                              duration=str(inputs.get("duration") or ""), actor="runtime", via="runtime")
        return {"case_id": staged["case_id"], "request_id": staged["request_id"]}
    except Exception:  # noqa: BLE001
        return {}


def _verify_lifted(op, proposal) -> tuple:
    """The read-back for a lifted ban is the opposite one: the address must NOT be among the active decisions any more."""
    from .response import _ip_in_posture
    ip = proposal.inputs.get("ip", "")
    try:
        posture = op.invoke("sentinel.triage", {}) or {}
    except Exception as e:  # noqa: BLE001
        return False, f"read-back failed: {type(e).__name__}"
    gone = bool(ip) and not _ip_in_posture(ip, posture)
    return gone, f"{'ban no longer present' if gone else 'ban STILL present'} for {ip}"


def two_person_required() -> bool:
    return os.environ.get("SENTINEL_REQUIRE_TWO_PERSON", "").strip().lower() in ("1", "true", "yes", "on")


def _execute_claimed(st: CaseStore, case, req: ActionRequest, recorded, *, operator, actor: str = "", via: str = "legacy", role: str = "") -> dict:
    request_id, case_id = req.request_id, case.case_id
    att = _ATTEMPTS.setdefault(request_id, {"n": 0, "last": 0})
    prev_att, prev_req = dict(att), req
    with _LOCK:
        att["n"] += 1
        att["last"] = _NOW()
        _set_state(st, req, ActionState.FAILED)
        try:
            _persist(st)
        except statefile.StateUnavailable as e:
            st.actions[request_id] = prev_req
            _ATTEMPTS[request_id] = prev_att
            raise ExecutionError(f"not executed: state could not be saved ({e})") from None

    ext = err = vdetail = ""
    verified = False
    op = None
    try:
        from .response import execute_response, propose_response, verify_response
        op = operator or _operator()
    except Exception:  # noqa: BLE001 - kernel (agentic_os) absent -> direct core effect below
        op = None
    try:
        if op is not None:
            proposal = propose_response(op, req, case_id=case_id)
            rr = execute_response(op, proposal, decision=recorded)      # the real ban, under the recorded decision
            ext, err = rr.external_ref, rr.error
            if rr.status == "SUCCEEDED":
                if req.capability == "sentinel.unblock_ip":
                    verified, vdetail = _verify_lifted(op, proposal)
                else:
                    ver = verify_response(op, proposal, rr)
                    verified, vdetail = ver.verified, ver.detail
        else:
            result = core.block_ip(dict(req.parameters)) or {}
            if result.get("status") == "error":
                err = result.get("error", "block failed")
            else:
                ext = str(result.get("id") or result.get("decision_id") or "")
            verified = (not err) and bool(result.get("ip_blocked"))
            vdetail = ("ban present" if verified else "ban not observed") + f" for {req.parameters.get('ip', '')}"
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"

    status = "SUCCEEDED" if not err else "FAILED"
    if status == "SUCCEEDED":
        vstate = "verified" if verified else "unverified"
    else:
        vstate = "failed"
    vrec = {"state": vstate, "detail": vdetail or err, "at": history_store.now_iso()}
    with _LOCK:
        receipt = st.put_receipt(ActionReceipt(request_id=request_id, decision_id=recorded.decision_id,
                                               status=status, external_ref=ext, error=err))
        _set_state(st, req, ActionState.EXECUTED if status == "SUCCEEDED" else ActionState.FAILED)
        if status == "SUCCEEDED" and verified:
            case.status = CaseStatus.CONTAINED        # CONTAINED is claimed only for a ban that was read back
        elif status == "SUCCEEDED":
            case.status = CaseStatus.INVESTIGATING    # the call succeeded, the read-back did not confirm it: not contained
        st.put_case(case)
        try:
            _persist(st)
            hs = history_store.get()
            with hs.transaction():
                hs.sync_store(st, attempts=_ATTEMPTS)
                hs.record_receipt(receipt.to_dict(), case_id=case_id, actor_user=actor or recorded.actor, via=via, dry_run=False, verification=vrec)
        except (statefile.StateUnavailable, history_store.StoreUnavailable) as e:    # the ban happened; say that the record could not be saved
            vdetail = (vdetail + f" [state not persisted: {e}]").strip()
    return {"executed": status == "SUCCEEDED", "dry_run": False, "receipt": receipt.to_dict(),
            "verification": {"verified": verified, "detail": vdetail}, "verification_record": vrec, "case_status": case.status.value}


def _operator():
    from .operator import build_edge_sentinel_operator
    return build_edge_sentinel_operator()
