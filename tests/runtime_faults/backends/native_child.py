"""One phase of one scenario on the native Mission Runtime, as a process of its own. Test only.

The spec is the JSON file named by ``W0_SPEC``. Phases:

  start      create the synthetic mission and run it
  recover    a restarted service: the product's boot recovery (``service.rehydrate_in_flight``: rehydrate + ``grant_resume``), then ``run``
  approve    boot recovery, then an authenticated person approves the open gate
  reconcile  boot recovery, then ticks of the product's ``ReconciliationSupervisor`` with a read-only probe of the provider
  revoke     the owner's authority is revoked in the durable envelope store
  settle_by_operator  an operator that shares the ledger confirms the effect: the commit step's dispatched reservation is settled

The runtime is assembled as a production-profile service would be: durable envelope store and ledger, the JSONL event log with its anchor,
the product's HTTP operator client. The provider is the observer; this process knows its URL and nothing about its journal.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import quote
from tests._grants import registry_grants

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from tests.runtime_faults.backends import native_hooks  # noqa: E402

with open(os.environ["W0_SPEC"], encoding="utf-8") as _fh:
    SPEC = json.load(_fh)
RUN = Path(SPEC["run_dir"])
STATE = RUN / "state"

control = native_hooks.Control(SPEC)
native_hooks.install(control, str(RUN))
if SPEC.get("mutant"):
    native_hooks.mutate(SPEC["mutant"])

import agentic_os  # noqa: E402
from agentic_os.evidence_query.authz import StaticCeiling  # noqa: E402
from agentic_os.mission.authority import (AuthorityEnvelope, AuthorityGuard, AutonomyBudget, Grant,  # noqa: E402
                                          SqliteEnvelopeStore, SqliteLedger)
from agentic_os.mission.executor import Executor  # noqa: E402
from agentic_os.mission.operators import HTTPOperatorClient  # noqa: E402
from agentic_os.mission.principal import default_issuer  # noqa: E402
from agentic_os.mission.probes import ProbeOutcome, ProbeRegistry, ProbeResult, Qualification  # noqa: E402
from agentic_os.mission.reconcile_jobs import ReconcileJobs, ReconciliationSupervisor, RetryPolicy  # noqa: E402
from agentic_os.mission.registry import CapabilityRegistry  # noqa: E402
from agentic_os.mission.runtime import MissionRuntime, ServiceResume  # noqa: E402
from agentic_os.mission.service import rehydrate_in_flight  # noqa: E402
from agentic_os.mission.store import EventStore  # noqa: E402
from agentic_os.mission.types import CapabilityManifest, CapabilitySpec, ExecutionIntent, IntentStep  # noqa: E402
from agentic_os.mission.util import _urllib_get, _urllib_transport  # noqa: E402
from agentic_os.overlays import Principal  # noqa: E402

TENANT, OWNER = "acme", "owner"
ENVELOPE = f"{TENANT}:{OWNER}"
AUTHORITY_DB = str(STATE / "authority.db")
_headers = threading.local()


def transport(url, body, headers, timeout):
    return _urllib_transport(url, body, {**headers, **getattr(_headers, "extra", {})}, timeout)


class Client:
    """The product's HTTP operator client, with the two kill points around the send and the reservation id passed to the observer."""

    def __init__(self, inner):
        self.inner = inner

    def invoke(self, operator, capability, inputs, idempotency_key):
        claims = inputs.get("_exec_auth") or {}
        _headers.extra = {"X-W0-Lease-Id": str(claims.get("lease_id") or ""), "X-W0-Attempt": str(claims.get("attempt") or "")}
        control.point("operator.invoke:before", capability)
        result = self.inner.invoke(operator, capability, inputs, idempotency_key)
        control.point("operator.invoke:after", capability)
        return result


def registry():
    gated = SPEC.get("gate") == "approval"
    declared = {"idempotency": SPEC["idempotency"]} if SPEC.get("idempotency") else {}
    reg = CapabilityRegistry()
    reg.register(CapabilityManifest("w0", [
        CapabilitySpec("w0.prepare", "w0", provides=["prepared"], side_effecting=True, **declared),
        CapabilitySpec("w0.commit", "w0", provides=["committed"], side_effecting=True, approval_required=gated, **declared),
        CapabilitySpec("w0.notify", "w0", provides=["notified"], side_effecting=True, **declared)]))
    return reg


class Plan:
    """prepare -> commit -> notify (``chain``), or prepare -> {commit, notify} in one wave (``fan``)."""

    def plan(self, mission_id, goal, context):
        after = "prepared" if SPEC.get("shape") == "fan" else "committed"
        return ExecutionIntent(mission_id=mission_id, steps=[
            IntentStep(outcome="prepared", need="prepare"),
            IntentStep(outcome="committed", need="commit", inputs_from=["prepared"]),
            IntentStep(outcome="notified", need="notify", inputs_from=[after])])


def principal(name, kind, tenant, roles=()):
    return default_issuer().issue(Principal(name, kind, roles, tenant), method="w0-harness")


def build():
    STATE.mkdir(exist_ok=True)
    envelopes = SqliteEnvelopeStore(AUTHORITY_DB)
    if envelopes.get(ENVELOPE) is None:
        now = time.time()
        envelopes.put(AuthorityEnvelope(tenant=TENANT, principal=OWNER, mission_id=ENVELOPE, issued_at=now - 10, expires_at=now + 3000,
                                        grants=(Grant("w0.*", covers_dynamic_risk=True),), budget=AutonomyBudget(usd=1000, max_actions=1000)))
    guard = AuthorityGuard(envelopes, SqliteLedger(AUTHORITY_DB + ".usage"))
    client = Client(HTTPOperatorClient({"w0": SPEC["provider_url"]}, timeout=float(SPEC.get("client_timeout_s", 20)), transport=transport))
    return MissionRuntime(registry(), Executor(client), store=EventStore(str(STATE / "events.jsonl")), planner=Plan(),
                          authority=guard, max_concurrency=int(SPEC.get("concurrency", 1)),
                          service_resume=ServiceResume(principal("w0-service", "service", "*"), StaticCeiling({"evidence"})))


def mission_id():
    with open(RUN / "mission.json", encoding="utf-8") as fh:
        return json.load(fh)["mission_id"]


def probe(context):
    key = str((context.lease.get("meta") or {}).get("idempotency_key") or "")
    capability = str((context.lease.get("meta") or {}).get("capability") or "")
    control.point("probe:before_lookup", capability)
    answer = _urllib_get(f"{SPEC['provider_url']}/lookup?key={quote(key, safe='')}", 10)
    control.point("probe:after_lookup", capability)
    evidence = {"kind": "provider_record", "reference": f"observer lookup of {key}"[:200]}
    if answer.get("found") is True:
        result = answer["result"]
        return ProbeResult(ProbeOutcome.CONFIRMED_EXECUTED, evidence=evidence, observed_at=context.now, provider_ref=result["provider_object_id"], result=result)
    if answer.get("found") is False:
        return ProbeResult(ProbeOutcome.CONFIRMED_NOT_EXECUTED, evidence=evidence, observed_at=context.now, authoritative_negative=True)
    return ProbeResult(ProbeOutcome.INCONCLUSIVE, detail="the provider could not say")


def recovered(rt):
    """The product's boot recovery. Returns the mission when it is held by this process (terminal missions are not restored)."""
    rehydrate_in_flight(rt)
    return rt._missions.get(mission_id())


def phase(rt, out):
    name = SPEC["phase"]
    if name == "start":
        mission = rt.create_mission("w0 synthetic mission", policy_refs=registry_grants(rt), tenant=TENANT, principal=OWNER)
        with open(RUN / "mission.json", "w", encoding="utf-8") as fh:
            json.dump({"mission_id": mission.id}, fh)
        control.armed = True
        rt.run(mission.id)
    elif name == "recover":
        mission = recovered(rt)
        if mission is not None:
            control.armed = True
            rt.run(mission.id)
    elif name == "approve":
        mission = recovered(rt)
        pending = rt.repo.pending_human(mission_id()) if mission is not None else None
        out["pending_before"] = (pending or {}).get("capability")
        if pending:
            control.armed = True
            rt.approve(mission.id, pending["node_id"], "approve", principal=principal("w0-approver", "user", TENANT, ("approver",)))
    elif name == "reconcile":
        recovered(rt)
        probes = ProbeRegistry()
        probes.register("w0.*", probe, Qualification("w0-observer", eventually_consistent=False, authoritative_negative=True))
        offset = 1000.0 * SPEC["index"]                    # later than any claim a killed supervisor left behind
        supervisor = ReconciliationSupervisor(rt, ReconcileJobs(str(STATE / "jobs.db")), probes,
                                              policy=RetryPolicy(max_probes=3, initial_s=0, max_s=0, jitter=0),
                                              owner=f"w0-supervisor-{SPEC['index']}", clock=lambda: time.time() + offset, claim_s=1.0)
        control.armed = True
        ticks = []
        for _ in range(4):
            report = supervisor.tick()
            ticks.append({"probed": len(report.probed), "resolved": len(report.resolved), "escalated": len(report.escalated)})
        out["ticks"] = ticks
    elif name == "revoke":
        rt.authority.envelopes.revoke(ENVELOPE)
        out["revoked_at"] = time.time()
    elif name == "settle_by_operator":
        settled = [lease["lease_id"] for lease in rt.authority.outstanding(ENVELOPE, detail=True)
                   if (lease.get("meta") or {}).get("capability") == "w0.commit" and lease["state"] == "dispatched"
                   and rt.authority.settle(lease["lease_id"])]
        out["settled"] = settled
    else:
        raise ValueError(f"unknown phase {name!r}")


def main() -> int:
    out = {"phase": SPEC["phase"], "index": SPEC["index"], "product_path": os.path.dirname(os.path.abspath(agentic_os.__file__))}
    code = 0
    try:
        rt = build()
        try:
            phase(rt, out)
        finally:
            control.armed = False
            if (RUN / "mission.json").exists():
                mid = mission_id()
                state = rt.repo.state(mid)
                out["mission_id"], out["state"] = mid, state.value if state else None
                out["quarantined"] = rt.quarantined.get(mid)
    except Exception as e:  # noqa: BLE001 - reported to the driver, which decides what it means
        out["error"] = f"{type(e).__name__}: {e}"[:600]
        out["traceback"] = traceback.format_exc()[-3000:]
        code = 1
    with open(RUN / f"result-{SPEC['index']}.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh)
    return code


if __name__ == "__main__":
    sys.exit(main())
