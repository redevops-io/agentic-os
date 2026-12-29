"""Sentinel timer worker. No request route, caller-supplied actions or ambient grant."""
from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path

from agentic_os.mission import authority, control_auth
from agentic_os.mission.executor import Executor
from agentic_os.mission.operator_sdk import LocalOperatorClient, Operator, capability
from agentic_os.mission.principal import principal_of_caller
from agentic_os.mission.registry import CapabilityRegistry
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.store import EventStore
from . import history_store, live
from .case_store import CaseStore
from .evidence import canonical_json, sha256_hex

PROFILE = "projects.directory-access.v1"
TENANT = "sentinel-ops"


def capability_id(target):
    return "projects.secrets.restrict_" + sha256_hex(target)[:24]


def exchange(verb):
    # Only this closed, synchronous pipe to the host can obtain a fresh readback.
    nonce = secrets.token_hex(16)
    print(verb, nonce, flush=True)
    answer = json.loads(input())
    if answer.pop("nonce") != nonce:
        raise ValueError("stale host response")
    return answer


def mission_runtime(root, target, request, receipt, invoke):
    cap = capability_id(target)

    def correct(_):
        result = invoke("restrict")
        if result != {"applied": target}:
            raise RuntimeError("effect uncertain")
        return {"target": target, "request_id": request, "receipt_id": receipt}

    op = Operator("projects", [capability(
        cap, correct, provides=["target"], permissions=[cap], side_effecting=True,
        outputs={"target": "string", "request_id": "string", "receipt_id": "string"},
        resource_keys=[target], idempotency="none",
    )])
    registry = CapabilityRegistry()
    registry.register(op.manifest)
    log = root / "corrective.jsonl"
    return MissionRuntime(registry, Executor(LocalOperatorClient({op.name: op})),
                          store=EventStore(str(log), require_anchor=log.exists()),
                          authority=authority.authority_from_env())


def _proof(rt, mid, case, target, req, rid):
    """Require an authorized, completed invocation in the anchored local runtime store."""
    events = rt.store.for_mission(mid)
    if not events or not rt.store.check_integrity(mid).ok:
        raise ValueError("unavailable corrective ledger")
    created = events[0].payload
    cap = capability_id(target)
    if (created.get("tenant") != TENANT or created.get("authenticated_actor") != "requester:" + TENANT
            or created.get("goal") != "Restrict " + target + " for " + case
            or created.get("selected_capability") != cap):
        raise ValueError("wrong Mission binding")
    calls = [e for e in events if e.type in ("ScopeAuthorized", "NodeDispatched", "NodeSucceeded")]
    if [e.type for e in calls] != ["ScopeAuthorized", "NodeDispatched", "NodeSucceeded"]:
        return None
    node = calls[0].payload["node_id"]
    if not all(e.payload["node_id"] == node and e.payload["capability"] == cap for e in calls):
        raise ValueError("conflicting operation identity")
    if calls[-1].payload["result"] != {"target": target, "request_id": req, "receipt_id": rid}:
        raise ValueError("wrong receipt binding")
    if not any(e.type == "MissionOutcome" and e.payload.get("success") is True for e in events):
        return None
    return {"mission": mid, "operation": node, "scope": calls[0].hash, "action": calls[-1].hash,
            "capability": cap, "request": req, "receipt": rid, "tenant": TENANT}


def _record(hs, case, finding, proof, qa):
    # The external QA runner measures the same resource through a separate process.
    # Never infer success from a successful operator return.
    target = finding["target"]
    if (qa["target"] != target or qa["profile"] != PROFILE or qa["run"] == finding["run"]
            or qa["at"] <= finding["at"] or qa["mode"] != "0700" or qa["host_denied"] != 5 or qa["binds"] != 7
            or qa["healthy"] is not True or qa["deployment"] != finding["deployment"]):
        return False
    binding = {"case": case, "finding": finding, "execution": proof, "retest": qa}
    digest = sha256_hex(binding)
    record = dict(kind="qa.retest", finding_run_id=finding["run"], run_id=qa["run"],
                  manifest_digest=digest, target_id=target, profile=PROFILE,
                  outcome="VERIFIED", note="Independent directory QA. Receipt " + proof["receipt"])
    st = CaseStore()
    live._rehydrate_manual(st)
    if live.finding_run_of(case, st) != finding["run"]:
        raise ValueError("original finding mismatch")
    # Sync only this case: stale copies of other investigations must never be republished.
    st.cases = {case: st.cases[case]}
    request = proof["request"]
    now = history_store.now_iso()
    with hs.transaction():
        hs.run("INSERT INTO actions VALUES(?,?,?,?,?,?,?,?,?,?)",
               (request, case, proof["capability"], canonical_json({"target": target, "mode": "0700"}),
                digest, "SUCCEEDED", 1, 0, now, now))
        hs.record_decision(dict(decision_id=proof["scope"], request_id=request, actor="mission-runtime",
                                approved=True, rationale="ScopeAuthorized", at=now), case_id=case, via="runtime")
        hs.record_receipt(dict(receipt_id=proof["receipt"], request_id=request, decision_id=proof["scope"],
                               external_ref=proof["mission"], status="SUCCEEDED", at=now),
                          case_id=case, actor_user="sentinel", via="corrective", dry_run=False,
                          verification=dict(state="verified", detail=canonical_json(binding), at=now))
        hs.run("INSERT INTO runtime_receipts VALUES(?,?,?,?,?,?)",
               (proof["receipt"], TENANT, proof["mission"], proof["operation"], proof["capability"], request))
        live.resolve_finding_case(case, record, actor="sentinel", via="corrective", st=st)
        hs.append("corrective.resolved", case_id=case, request_id=request, via="corrective",
                  detail={"target": target, "digest": digest, "mission": proof["mission"]})
    return True


def tick(root, target, invoke=exchange):
    """One serialized poll. Reconcile any outstanding operation before considering another."""
    hs = history_store.get()
    if not hs.persistent or os.environ.get("AGENTIC_OS_PROFILE") != "production":
        raise RuntimeError("durable production stores required")
    last = hs.one("SELECT case_id,detail_json,type FROM history WHERE via='corrective' "
                  "AND type IN ('corrective.open','corrective.started','corrective.resolved') ORDER BY seq DESC LIMIT 1")
    state = json.loads(last["detail_json"]) if last else {}
    if last and state["target"] != target:
        raise RuntimeError("target changed")
    probe = invoke("probe")
    if probe["target"] != target or probe["profile"] != PROFILE:
        raise ValueError("QA target mismatch")
    if not last or last["type"] == "corrective.resolved":
        if probe["mode"] == "0700":
            ok = probe["host_denied"] == 5 and probe["binds"] == 7 and probe["healthy"]
            if last:
                prior = hs.one("SELECT detail_json FROM history WHERE case_id=? AND type='corrective.regression' "
                               "ORDER BY seq DESC LIMIT 1", (last["case_id"],))
                summary = {key: probe[key] for key in ("target", "deployment", "services", "host_denied", "binds")}
                if not prior or json.loads(prior["detail_json"])["observed"] != summary:
                    hs.append("corrective.regression", case_id=last["case_id"], via="corrective",
                              detail={"observed": summary, "run": probe["run"], "at": probe["at"],
                                      "passed": ok, "receipt_digest": state["digest"]})
            return "compliant" if ok else "investigate"
        event = dict(kind="qa.finding", severity="high", subject="qa-run:" + probe["run"],
                     source="directory-qa", tenant=TENANT,
                     detail=f"Projects directory mode {probe['mode']} differs from 0700. Unprivileged paths readable: {5 - probe['host_denied']}/5. Source of drift unknown. "
                            f"Deployment {probe['deployment']}. Target {target}.")
        with hs.transaction():
            case = live.ingest_agent_event(event, actor="sentinel", via="corrective", st=CaseStore())["case_id"]
            state = {"target": target, "finding": probe, "previous": last["case_id"] if last else ""}
            hs.append("corrective.open", case_id=case, via="corrective", detail=state)
    else:
        case = last["case_id"]
    finding = state["finding"]
    req = "req-" + sha256_hex([case, target])[:32]
    rid = "rc-" + sha256_hex([req, finding])[:32]
    rt = mission_runtime(root, target, req, rid, invoke)
    try:
        if "mid" not in state:
            if (probe["mode"] not in ("0711", "0750", "0755", "0770", "0775", "0777")
                    or probe["mode"] != finding["mode"] or not probe["healthy"] or probe["binds"] != 7):
                return "investigate"
            token = os.environ["AGENTIC_OS_TENANT_TOKENS"].split("=", 1)[1]
            actor = principal_of_caller(control_auth.resolve_caller(None, token))
            cap = capability_id(target)
            m = rt.create_mission("Restrict " + target + " for " + case, tenant=TENANT, principal=actor,
                                  selected_capability=cap, bind_selected=True, policy_refs=[cap])
            state["mid"] = m.id
            hs.append("corrective.started", case_id=case, via="corrective", detail=state)
            rt.run(m.id)
        mid = state["mid"]
        proof = _proof(rt, mid, case, target, req, rid)
        if not proof:
            dispatched = any(e.type == "NodeDispatched" for e in rt.store.for_mission(mid))
            status = "reconcile" if dispatched else "approval_required"
        else:
            status = "resolved" if _record(hs, case, finding, proof, invoke("probe")) else "verification_failed"
        previous = hs.one("SELECT type FROM history WHERE case_id=? AND via='corrective' ORDER BY seq DESC LIMIT 1", (case,))
        if status != "resolved" and previous["type"] != "corrective." + status:
            hs.append("corrective." + status, case_id=case, via="corrective", detail={"mission": mid})
        return status
    finally:
        rt.store.close()


def main():
    import fcntl

    os.umask(0o077)
    root = Path("/state")
    target = (root / "target").read_text().strip()
    if not target:
        raise SystemExit("missing target")
    os.environ.update(AGENTIC_OS_PROFILE="production", AGENTIC_OS_GATE_READS="1",
                      AGENTIC_OS_TENANT_TOKENS=TENANT + "=" + secrets.token_hex(32),
                      AGENTIC_OS_AUTHORITY_DB=str(root / "authority.db"),
                      AGENTIC_OS_REPLAY_DB=str(root / "replay.db"),
                      AGENTIC_OS_APPROVAL_SECRET=(root / "approval.secret").read_text().strip(),
                      SENTINEL_STATE_DIR="/history")
    with os.fdopen(os.open(root / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if sys.argv[1:] == ["provision"]:
            from agentic_os.mission import authority_cli
            authority_cli.put_envelope(None, tenant=TENANT, principal_id="requester:" + TENANT,
                                       grants=[capability_id(target)], usd=0, max_actions=3, days=30, max_tier=1)
            print("provisioned", capability_id(target), flush=True)
        elif not sys.argv[1:]:
            print("result", tick(root, target), flush=True)
        else:
            raise SystemExit("unexpected arguments")


if __name__ == "__main__":
    main()
