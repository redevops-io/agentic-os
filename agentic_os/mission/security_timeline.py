"""Read-only projection of the authenticated mission ledger. No inputs, results or approval bodies."""
from __future__ import annotations

import hashlib
import json

from .events import SCHEMA_VERSION
from .integrity import prove_integrity

KINDS = {
    "PolicyEvaluated": ("policy_decision", "observed"),
    "AuthorityDeclined": ("policy_decision", "denied"),
    "StandingGrantDeclined": ("policy_decision", "denied"),
    "NodeDispatched": ("capability_invocation", "attempted"),
    "NodeSucceeded": ("tool_result", "completed"),
    "NodeFailed": ("tool_result", "failed"),
    "VerificationRecorded": ("verification", "observed"),
}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def security_page(runtime, mid, tenant, after, limit):
    """Use mission-local offsets, since global sequence numbers legitimately skip other tenants."""
    if after < 0 or not 1 <= limit <= 128:
        raise ValueError("invalid page")
    entries = runtime.store.for_mission(mid)
    if not entries or not prove_integrity(runtime.store, mid).ok or entries[0].type != "MissionCreated":
        raise ValueError("unavailable ledger")
    created = entries[0].payload
    if not tenant or created.get("tenant") != tenant:
        raise ValueError("unavailable scope")
    # A legacy log can contain an arbitrary principal name. Only use an issuer-verified binding.
    actor = created.get("authenticated_actor", "")
    records, capabilities, parents = [], {}, {}
    seen_envelopes = set()
    for e in entries:
        p = e.payload
        if e.type not in KINDS and e.type != "RuntimeEvent":
            continue
        if e.type == "RuntimeEvent":
            if p.get("schema_version") != SCHEMA_VERSION or p.get("mission_id") != mid:
                raise ValueError("incompatible envelope")
            # Ledger append retries have new entry hashes. Preserve distinct bodies under
            # the same event id for integrity reconciliation, even if redaction hides the diff.
            fingerprint = _digest(p)
            if fingerprint in seen_envelopes:
                continue
            seen_envelopes.add(fingerprint)
            data = p.get("payload") or {}
            node = data.get("operation_id", "")
            kind, status = p["event_type"], p["result_status"]
            cap = p.get("capability_id", "")
            parent = p.get("parent_event_id", "")
            session = p.get("session_id", "")
            target = _digest(data["target"]) if data.get("target") else ""
            event_id, timestamp = p["event_id"], p["timestamp"]
            link = "explicit" if parent else "missing"
            result = {}
        else:
            node = p.get("node_id", "")
            kind, status = KINDS[e.type]
            if e.type == "PolicyEvaluated":
                effect = str(p.get("effect", "")).lower()
                status = {"deny": "denied", "allow": "completed"}.get(effect, "observed")
            cap = p.get("capability") or capabilities.get(node, "")
            capabilities[node] = cap
            session = ""
            # A node is the runtime's operation identity. Do not invent an external resource id.
            target = ""
            event_id, timestamp = "ledger-" + str(e.seq), e.ts
            parent = parents.get((node, cap), "")
            link = "inferred" if parent else "root"
            if kind != "verification":
                parents[node, cap] = event_id
            result = p.get("result") if e.type == "NodeSucceeded" else {}
        result = result if isinstance(result, dict) else {}
        records.append(dict(sequence=len(records) + 1, ledger_sequence=e.seq, event_id=event_id,
                            schema=SCHEMA_VERSION, event_time=timestamp, operation_id=node,
                            session_id=session, capability_id=cap, target=target, event_type=kind,
                            result_status=status, parent_event_id=parent, relationship=link,
                            receipt_id=result.get("receipt_id", ""), request_id=result.get("request_id", ""),
                            digest=e.hash, clock="logical" if e.type == "RuntimeEvent" else "ledger"))
    if after > len(records):
        raise ValueError("ledger regressed")
    return dict(source="mission", tenant=tenant, actor=actor, mission_id=mid, head=len(records),
                previous_digest=records[after - 1]["digest"] if after else "",
                items=records[after:after + limit])
