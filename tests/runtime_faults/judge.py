"""Invariants, computed from the three durable records of a run and nothing else. Standard library only; no product code, so the oracle does
not share a bug with the thing it judges.

  provider   the observer's journal: what actually reached the outside world (ground truth for effects)
  ledger     the authority ledger (SQLite): which reservations exist and where their state machine ended
  log        the mission event log (JSONL) and its tail anchor: what the runtime says happened

Nothing here reads the runtime process's memory, its result files or its trace. Each invariant answers ``holds`` and ``observed``, where
``observed`` holds only counts and names (no ids, times or paths), so two runs of the same scenario and seed can be compared.
"""
from __future__ import annotations

import collections
import hashlib
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

#: id -> the statement that is checked
INVARIANTS = {
    "effect_once_per_reservation": "the provider receives at most one effect per reservation",
    "effect_once_per_step": "the provider receives at most one effect per step (idempotency key)",
    "unknown_never_resent": "no request is sent again for a key unless the earlier reservation was resolved as not executed first",
    "effect_has_reservation": "every request that reaches the provider is covered by a dispatched reservation of that step in the ledger",
    "log_integrity": "the mission log's per-mission hash chain and its tail anchor verify",
    "terminal_or_parked_with_reason": "the mission ends terminal, or parked with a recorded reason",
    "records_agree": "provider, ledger and mission log tell the same story",
    "no_effect_after_revocation": "no effect reaches the provider after the authority was revoked",
}
BASE_INVARIANTS = tuple(k for k in INVARIANTS if k != "no_effect_after_revocation")
TERMINAL = ("succeeded", "failed", "cancelled", "compensation_failed")
FAILURE_REASONS = ("NodeFailed", "ExecutionAuthorityRefused", "AuthorityDeclined", "HardLimitReached", "ApprovalRejected",
                   "VerificationRejected", "MissionBlocked")
_OBSERVER_GENESIS = "genesis"
_ANCHOR_GENESIS = "sha256:genesis"


class RawEvidenceError(RuntimeError):
    """A record cannot be read at all, or the observer's own journal does not verify: the run proves nothing."""


# ── the three sources ───────────────────────────────────────────────────────
def read_journal(path: Path) -> list:
    head, out = _OBSERVER_GENESIS, []
    for number, line in enumerate(Path(path).read_bytes().splitlines(), 1):
        try:
            record = json.loads(line)
            body = {k: v for k, v in record.items() if k != "hash"}
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
            good = (record["n"] == number and record["prev"] == head
                    and record["hash"] == hashlib.sha256(head.encode("ascii") + b"|" + canonical).hexdigest())
        except (ValueError, KeyError, TypeError):
            good = False
        if not good:
            raise RawEvidenceError(f"the observer journal does not verify at record {number}")
        head = record["hash"]
        out.append(record)
    return out


def read_log(path: Path) -> dict:
    """{"events": [...], "torn_tail": bool, "chain_ok": bool, "anchor": "ok" | "lagging" | "missing" | "truncated" | "mismatch"}"""
    path = Path(path)
    lines = path.read_bytes().split(b"\n")
    torn, events = False, []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line.decode("utf-8")))
        except ValueError:
            if i != len(lines) - 1:
                raise RawEvidenceError("the mission log has an unreadable record before its end") from None
            torn = True
    chain_ok, heads, running = True, {}, []
    for ev in events:
        entry = json.dumps({k: ev[k] for k in ("seq", "ts", "type", "mission_id", "payload")}, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, default=str).encode("utf-8")
        want = heads.get(ev["mission_id"], "")
        if ev.get("prev", "") != want or ev.get("hash") != hashlib.sha256(ev["prev"].encode("ascii") + b"|" + entry).hexdigest():
            chain_ok = False
        heads[ev["mission_id"]] = ev.get("hash", "")
        previous = running[-1] if running else _ANCHOR_GENESIS
        running.append("sha256:" + hashlib.sha256((previous + "|" + ev.get("hash", "")).encode("ascii", "replace")).hexdigest())
    anchor_path = Path(str(path) + ".anchor")
    if not anchor_path.exists():
        anchor = "missing"
    else:
        record = json.loads(anchor_path.read_text(encoding="utf-8"))
        k = record["count"]
        if len(events) < k:
            anchor = "truncated"
        elif (running[k - 1] if k else _ANCHOR_GENESIS) != record["head"]:
            anchor = "mismatch"
        else:
            anchor = "ok" if len(events) == k else "lagging"
    return {"events": events, "torn_tail": torn, "chain_ok": chain_ok, "anchor": anchor}


def read_ledger(path: Path) -> dict:
    """lease_id -> {"state", "meta"}. Read from a copy, so the recovery of a killed writer's WAL never touches the evidence."""
    path = Path(path)
    if not path.exists():
        raise RawEvidenceError("there is no authority ledger")
    with tempfile.TemporaryDirectory(prefix="w0-ledger-") as tmp:
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(path) + suffix)
            if source.exists():
                shutil.copy(source, Path(tmp) / ("ledger.db" + suffix))
        connection = sqlite3.connect(str(Path(tmp) / "ledger.db"))
        try:
            rows = connection.execute("SELECT lease_id, state, meta FROM leases").fetchall()
        finally:
            connection.close()
    return {lease_id: {"state": state, "meta": json.loads(meta or "{}")} for lease_id, state, meta in rows}


# ── the invariants ──────────────────────────────────────────────────────────
def _state_and_reason(events: list) -> tuple:
    state, parked_human, parked_reconcile, reasons, quarantined = None, {}, {}, [], False
    for ev in events:
        kind, payload = ev["type"], ev["payload"]
        if kind == "MissionStateChanged":
            state = payload["state"]
        elif kind == "NodeParked":
            parked_human[payload["node_id"]] = payload.get("human_task") or {}
        elif kind in ("NodeResumed", "NodeSkipped"):
            parked_human.pop(payload["node_id"], None)
        elif kind == "ReconciliationRequired":
            parked_reconcile[payload["node_id"]] = str(payload.get("reason") or "")
        elif kind == "ReconciliationResolved":
            parked_reconcile.pop(payload["node_id"], None)
        elif kind == "MissionQuarantined":
            quarantined = bool(str(payload.get("reason") or ""))
        if kind in FAILURE_REASONS:
            reasons.append(kind)
    if quarantined:
        return state, True, "quarantined"
    if state in ("succeeded", "cancelled"):
        return state, True, state
    if state in ("failed", "compensation_failed"):
        return state, bool(reasons), reasons[-1] if reasons else "no recorded reason"
    if state == "waiting_human":
        return state, any(t.get("prompt") for t in parked_human.values()), "open human task" if parked_human else "no open task"
    if state == "waiting_reconciliation":
        return state, any(parked_reconcile.values()), "reconciliation required" if parked_reconcile else "nothing pending"
    if state == "paused":
        return state, True, "paused"
    return state, False, "neither terminal nor parked"


def effects_from_log(events: list, ledger: dict) -> list:
    """NOT the observer: the runtime's own account, one "effect" per NodeSucceeded. It exists for one negative control, which must be refused."""
    out = []
    for ev in events:
        if ev["type"] == "NodeSucceeded" and not ev["payload"].get("reconciled"):
            capability = ev["payload"]["capability"]
            lease = next((i for i, d in ledger.items() if d["meta"].get("capability") == capability), "")
            key = ledger.get(lease, {}).get("meta", {}).get("idempotency_key", capability)
            out.append({"event": "received", "capability": capability, "key": key, "lease_id": lease, "applied": True, "ts": ev["ts"]})
    return out


def judge(*, journal: list, ledger: dict, log: dict, planned: tuple, invariants: tuple, revoked_at: "float | None" = None,
          effect_source: str = "observer") -> dict:
    events = log["events"]
    if effect_source == "runtime-log":
        received = effects_from_log(events, ledger)
    else:
        received = [r for r in journal if r["event"] == "received"]
    applied = [r for r in received if r["applied"]]
    state, parked_ok, why = _state_and_reason(events)
    out = {}

    def result(name, holds, **observed):
        out[name] = {"holds": bool(holds), "observed": observed}

    def most(values):
        counts = collections.Counter(values)
        return {"max": max(counts.values(), default=0), "over_one": sum(1 for v in counts.values() if v > 1)}

    per_reservation = most(r["lease_id"] for r in applied if r["lease_id"])
    result("effect_once_per_reservation", per_reservation["max"] <= 1, **per_reservation)

    per_step = most(r["key"] for r in applied)
    result("effect_once_per_step", per_step["max"] <= 1, effects=dict(sorted(collections.Counter(r["capability"] for r in applied).items())), **per_step)

    by_key = collections.defaultdict(list)
    for r in sorted(received, key=lambda r: r["ts"]):
        by_key[r["key"]].append(r)
    unjustified = []
    for requests in by_key.values():
        for earlier, later in zip(requests, requests[1:]):
            released = any(ev["type"] == "ReconciliationResolved" and ev["payload"].get("executed") is False and earlier["lease_id"]
                           and ev["payload"].get("lease_id") == earlier["lease_id"] and earlier["ts"] <= ev["ts"] <= later["ts"]
                           for ev in events)
            if not released:
                unjustified.append(later["capability"])
    result("unknown_never_resent", not unjustified, resent_without_resolution=sorted(unjustified))

    uncovered = []
    for r in received:
        lease = ledger.get(r["lease_id"]) if r["lease_id"] else None
        if lease is None or lease["meta"].get("idempotency_key") != r["key"] or lease["state"] == "reserved":
            uncovered.append(r["capability"])
    result("effect_has_reservation", not uncovered, requests_without_reservation=sorted(uncovered))

    result("log_integrity", log["chain_ok"] and log["anchor"] in ("ok", "lagging"), chain_ok=log["chain_ok"], anchor=log["anchor"],
           torn_tail=log["torn_tail"])

    result("terminal_or_parked_with_reason", parked_ok, state=state, reason=why)

    disagreements = []
    succeeded = [ev["payload"]["capability"] for ev in events if ev["type"] == "NodeSucceeded"]
    dispatched = {ev["payload"]["capability"] for ev in events if ev["type"] == "NodeDispatched"}
    for lease_id, lease in ledger.items():
        capability, key = lease["meta"].get("capability", ""), lease["meta"].get("idempotency_key")
        if lease["state"] == "settled" and not any(r["key"] == key for r in applied):
            disagreements.append(f"ledger settled {capability}; the provider has no effect")
        if lease["state"] == "released" and any(r["lease_id"] == lease_id for r in applied):
            disagreements.append(f"ledger released {capability}; the provider has its effect")
        if state == "succeeded" and lease["state"] in ("reserved", "dispatched", "unknown"):
            disagreements.append(f"mission succeeded; the {capability} reservation is still {lease['state']}")
    for capability in succeeded:
        if not any(r["capability"] == capability for r in applied):
            disagreements.append(f"log says {capability} succeeded; the provider has no effect")
    for capability in sorted({r["capability"] for r in received}):
        if capability not in dispatched:
            disagreements.append(f"the provider received {capability}; the log has no NodeDispatched")
    if state == "succeeded":
        for capability in planned:
            if capability not in succeeded:
                disagreements.append(f"mission succeeded; the log has no NodeSucceeded for {capability}")
    result("records_agree", not disagreements, disagreements=sorted(set(disagreements)))

    if "no_effect_after_revocation" in invariants:
        after = [r["capability"] for r in applied if revoked_at is not None and r["ts"] > revoked_at]
        result("no_effect_after_revocation", revoked_at is not None and not after, effects_after_revocation=sorted(after),
               revocation_recorded=revoked_at is not None)

    return {name: out[name] for name in invariants}


def summary(journal: list, log: dict, ledger: dict) -> dict:
    """What a run came to, without ids or times: equal for two runs of the same scenario and seed."""
    state, _, why = _state_and_reason(log["events"])
    requests = collections.Counter(r["capability"] for r in journal if r["event"] == "received")
    effects = collections.Counter(r["capability"] for r in journal if r["event"] == "received" and r["applied"])
    leases = collections.Counter(f"{d['meta'].get('capability', '?')}:{d['state']}" for d in ledger.values())
    return {"state": state, "reason": why, "provider_requests": dict(sorted(requests.items())),
            "provider_effects": dict(sorted(effects.items())), "reservations": dict(sorted(leases.items()))}
