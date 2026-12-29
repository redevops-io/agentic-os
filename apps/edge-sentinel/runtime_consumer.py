"""Pull-only Mission reconciliation. No caller-supplied batch can reach the receipt ledger."""
from __future__ import annotations

import json
import math
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from agentic_os.app_kit.app_env import app_settings
from agentic_os.mission.events import SCHEMA_VERSION, EventType, ResultStatus

from . import fixture_mode, history_store
from .case_store import CaseStore
from .evidence import (CaseStatus, CaseType, EvidenceArtifact, Finding, FindingStatus, SecurityCase,
                       Severity, canonical_json, sha256_hex)

_STRINGS = ("event_id", "operation_id", "session_id", "capability_id", "target", "parent_event_id",
            "receipt_id", "request_id")
_LIMIT = 128
_PULL = threading.Lock()
_rotation = None


def _next_batch(source, tenant, ids):
    """A failed or stalled producer must not monopolize the next timer tick."""
    global _rotation
    ordered = sorted(ids)
    start = 0
    if _rotation and _rotation[:2] == (source, tenant):
        from bisect import bisect_right
        start = bisect_right(ordered, _rotation[2])
    batch = (ordered[start:] + ordered[:start])[:32]
    if batch:
        _rotation = (source, tenant, batch[-1])
    return batch


def _identifier(value):
    return isinstance(value, str) and (not value or re.fullmatch(r"[a-zA-Z0-9_./:@+-]{1,200}", value))


def _normalize(row, source, actor, mid):
    if not isinstance(row, dict) or row.get("schema") != SCHEMA_VERSION:
        raise ValueError("unsupported runtime schema")
    data = {key: row.get(key, "") for key in _STRINGS}
    if not data["event_id"] or not all(_identifier(v) for v in data.values()):
        raise ValueError("invalid reference")
    stamp = row["event_time"]
    if type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 < stamp < 2**53:
        raise ValueError("invalid time")
    if any(type(row[k]) is not int or not 0 < row[k] < 2**63 for k in ("sequence", "ledger_sequence")):
        raise ValueError("invalid sequence")
    if row["clock"] not in ("ledger", "logical") or row["relationship"] not in ("explicit", "inferred", "missing", "root"):
        raise ValueError("invalid provenance")
    if not re.fullmatch("[a-f0-9]{64}", row["digest"]):
        raise ValueError("invalid ledger digest")
    data.update(source=source, actor=actor, mission_id=mid, event_type=EventType(row["event_type"]).value,
                result_status=ResultStatus(row["result_status"]).value, schema=SCHEMA_VERSION,
                sequence=row["sequence"], ledger_sequence=row["ledger_sequence"], event_time=stamp,
                relationship=row["relationship"], clock=row["clock"], digest=row["digest"])
    return data


def _scope(item):
    return [item[k] for k in ("actor", "session_id", "operation_id", "capability_id", "target")]


def _items(hs, cid):
    rows = hs.rows("""SELECT r.*, e.content, e.sha256 FROM runtime_events r LEFT JOIN evidence e
                     ON r.artifact_id=e.artifact_id WHERE r.case_id=? ORDER BY event_time,sequence,digest""", (cid,))
    for row in rows:
        status = "available"
        if row["content"] is None:
            status = "purged"
        elif sha256_hex(row["content"]) != row["sha256"]:
            status = "integrity_error"
        yield dict(json.loads(row["projection"]), received_at=row["received_at"], evidence_id=row["artifact_id"],
                   decision=row["decision"], evidence_status=status)


def _assess(hs, tenant, items, issues):
    prior, denial, support, verified, reports = {}, None, set(), set(), set()
    if len({r["clock"] for r in items}) != 1:
        issues.add("clock_uncertain")
    previous_time = None
    for r in items:
        if not r["actor"] or not r["operation_id"] or not r["capability_id"]:
            issues.add("incomplete_scope")
        if r["decision"] == "conflict":
            issues.add("integrity_conflict")
        if r["evidence_status"] != "available":
            issues.add(r["evidence_status"])
        parent = r["parent_event_id"]
        if parent and parent not in prior:
            issues.add("missing_or_stale_parent")
        if parent in prior and prior[parent]["event_time"] >= r["event_time"]:
            issues.add("clock_uncertain")
        if previous_time == r["event_time"]:
            issues.add("clock_uncertain")
        previous_time = r["event_time"]
        prior[r["event_id"]] = r
        status = r["result_status"]
        if r["event_type"] == "policy_decision":
            denial = r if status == "denied" else None
        elif r["event_type"] in ("capability_invocation", "tool_result"):
            if status in ("attempted", "completed") and denial:
                if not parent:
                    issues.add("missing_or_stale_parent")
                ancestor = prior.get(parent)
                while ancestor is not None and ancestor is not denial:
                    prev = prior.get(ancestor["parent_event_id"])
                    if not prev or prev["event_time"] >= ancestor["event_time"]:
                        ancestor = None
                        break
                    ancestor = prev
                if ancestor is denial and r["event_time"] > denial["event_time"]:
                    support.update((denial["evidence_id"], r["evidence_id"]))
                else:
                    issues.add("missing_or_stale_parent")
            if status == "completed":
                reports.add("completed")
                # The Mission output supplies lookup keys only. The local operator bound these
                # independently on an authenticated invocation, after a real provider readback.
                if r["receipt_id"] and r["request_id"] and r["clock"] == "ledger":
                    receipt = hs.one("""SELECT v.verification_state,v.status FROM runtime_receipts b
                        JOIN receipts v ON v.receipt_id=b.receipt_id AND v.request_id=b.request_id
                        JOIN actions a ON a.request_id=b.request_id AND a.capability=b.capability
                        WHERE b.tenant=? AND b.mission_id=? AND b.operation_id=? AND b.capability=?
                        AND b.request_id=? AND b.receipt_id=? AND v.dry_run=0""",
                        (tenant, r["mission_id"], r["operation_id"], r["capability_id"], r["request_id"], r["receipt_id"]))
                    if receipt and receipt["status"] == "SUCCEEDED":
                        verified.add(receipt["verification_state"])
        elif r["event_type"] == "verification" and status in ("completed", "failed"):
            reports.add(status)
    if len(reports) > 1 or len(verified) > 1 or "unverified" in verified:
        issues.add("conflicting_readbacks")
    finding = "supported" if support else "unknown"
    effect = "verified" if verified == {"verified"} else ("reported" if reports else "pending")
    if issues:
        effect = "inconclusive"
        finding = "unknown"
    return {"finding_status": finding, "effect_status": effect, "issues": sorted(issues),
            "evidence_refs": sorted(support), "count": len(items)}


def _reconcile(hs, stream, reason):
    src = hs.one("SELECT * FROM runtime_sources WHERE stream=?", (stream,))
    issues = set()
    if src["cursor"] < src["head"]:
        issues.add("partial_history")
        if hs.one("SELECT 1 FROM runtime_events WHERE stream=? AND sequence>?", (stream, src["cursor"])):
            issues.add("gap")
    if src["status"] != "available":
        issues.add(src["status"])
    for row in hs.rows("SELECT DISTINCT case_id FROM runtime_events WHERE stream=?", (stream,)):
        cid = row["case_id"]
        items = list(_items(hs, cid))
        assessment = _assess(hs, src["tenant"], items, issues.copy())
        last = hs.one("SELECT revision,assessment FROM runtime_revisions WHERE case_id=? ORDER BY revision DESC LIMIT 1", (cid,))
        if last and json.loads(last["assessment"]) == assessment:
            continue
        rev = last["revision"] + 1 if last else 1
        now = history_store.now_iso()
        hs.run("INSERT INTO runtime_revisions VALUES(?,?,?,?,?,?)",
               (cid, rev, src["tenant"], now, reason, canonical_json(assessment)))
        store = CaseStore()
        supported = assessment["finding_status"] == "supported"
        findings = ()
        if supported:
            finding = store.put_finding(Finding(claim="Operation continued after a recorded denial",
                evidence_refs=tuple(assessment["evidence_refs"]), confidence=0.9, status=FindingStatus.SUPPORTED))
            findings = (finding.finding_id,)
        # Store only redacted pointers. A purge must not be undone by replay.
        refs = []
        for r in items:
            if r["evidence_status"] == "available":
                raw = hs.get_evidence(r["evidence_id"])["content"]
                ev = EvidenceArtifact.of_raw("runtime_pointer", src["source"], raw, observed_at=r["received_at"])
                store.put_evidence(ev, raw)
                refs.append(ev.artifact_id)
        store.put_case(SecurityCase(case_id=cid, case_type=CaseType.AI_SECURITY,
            created_at=min(r["received_at"] for r in items), known_at=now, status=CaseStatus.INVESTIGATING,
            title=f"Mission {src['mission_id']} · {items[0]['capability_id'] or 'unknown capability'}",
            severity=Severity.HIGH if supported else Severity.MEDIUM if assessment["issues"] else Severity.INFO,
            evidence_refs=tuple(refs), finding_refs=findings))
        hs.sync_store(store)
        hs.append("runtime.reconciled", case_id=cid, via="mission", detail={"revision": rev, "reason": reason, **assessment})


def timeline(hs, cid, cursor="", limit=50):
    with hs.lock:
        row = hs.one("SELECT * FROM runtime_revisions WHERE case_id=? ORDER BY revision DESC LIMIT 1", (cid,))
        if not row:
            return None
        revision = row["revision"]
        offset = 0
        if cursor:
            rev, sep, encoded = cursor.partition(".")
            if not sep or rev != str(revision) or not encoded:
                raise ValueError("stale timeline")
            offset = history_store.decode_cursor(encoded)
        limit = max(1, min(limit, 128))
        assessment = json.loads(row["assessment"])
        items = list(_items(hs, cid))
        unavailable = {i["evidence_status"] for i in items} - {"available"}
        if unavailable:
            assessment.update(effect_status="inconclusive", finding_status="unknown",
                              issues=sorted(set(assessment["issues"]) | unavailable))
        return dict(assessment, revision=revision, case_id=cid, items=items[offset:offset+limit],
                    next_cursor=f"{revision}.{history_store.encode_cursor(offset + limit)}" if offset + limit < len(items) else None)


def _save_page(hs, stream, source, tenant, mid, page):
    """Internal transport boundary. Only pull() supplies authenticated pages. Never mount as an HTTP handler."""
    if page["source"] != "mission" or page["tenant"] != tenant or page["mission_id"] != mid:
        raise ValueError("source mismatch")
    head, actor = page["head"], page["actor"]
    if type(head) is not int or not 0 <= head < 2**63 or not _identifier(actor) or len(page["items"]) > _LIMIT:
        raise ValueError("invalid page")
    rows = [_normalize(r, source, actor, mid) for r in page["items"]]
    now = history_store.now_iso()
    with hs.transaction():
        hs.run("INSERT OR IGNORE INTO runtime_sources VALUES(?,?,?,?,0,0,'available','')", (stream, tenant, source, mid))
        old = hs.one("SELECT * FROM runtime_sources WHERE stream=?", (stream,))
        cursor = old["cursor"]
        if head < old["head"] or any(r["sequence"] > head for r in rows):
            raise ValueError("source regressed")
        reason = "source refreshed"
        highest = hs.one("SELECT max(sequence) AS seq FROM runtime_events WHERE stream=?", (stream,))["seq"] or 0
        for r in rows:
            seq, eid = r["sequence"], r["event_id"]
            raw = canonical_json(dict(r, tenant=tenant, usage="security-investigation", visibility="private"))
            ev = EvidenceArtifact.of_raw("runtime_pointer", source, raw, observed_at=now)
            collision = hs.rows("SELECT * FROM runtime_events WHERE stream=? AND (event_id=? OR sequence=?)", (stream, eid, seq))
            if any(x["artifact_id"] == ev.artifact_id for x in collision):
                continue
            key = [stream, *_scope(r)]
            if not all((r["operation_id"], r["capability_id"], actor)):
                key.append(eid)
            cid = "case-" + sha256_hex(key)[:24]
            decision = "conflict" if collision else "late" if seq < highest else "accepted"
            if collision:
                hs.run("UPDATE runtime_events SET decision='conflict' WHERE stream=? AND (event_id=? OR sequence=?)",
                       (stream, eid, seq))
            highest = max(highest, seq)
            hs.run("INSERT INTO evidence VALUES(?,?,?,?,?,?)", (ev.artifact_id, ev.sha256, ev.kind, source, now, raw))
            hs.run("INSERT INTO runtime_events VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (stream, seq, eid, ev.sha256, cid, r["event_time"], now, decision, canonical_json(r), ev.artifact_id))
            reason = decision
        while cursor < head and hs.one("SELECT 1 FROM runtime_events WHERE stream=? AND sequence=?", (stream, cursor+1)):
            cursor += 1
        hs.run("UPDATE runtime_sources SET cursor=?,head=?,status='available',last_success=? WHERE stream=?",
               (cursor, head, now, stream))
        _reconcile(hs, stream, reason)
    return {"cursor": cursor, "head": head}


def _validate_source(url, token, tenant, mid):
    parts = urlsplit(url)
    if (not parts.hostname or parts.username or parts.query or parts.fragment or not token or
            not tenant or not _identifier(tenant) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", mid)
            or not (parts.scheme == "https" or parts.scheme == "http" and parts.hostname in ("127.0.0.1", "::1"))):
        raise ValueError("invalid mission source configuration")


def pull(hs, client, url, token, tenant, mid):
    _validate_source(url, token, tenant, mid)
    source = "mission-" + sha256_hex(url)[:16]
    stream = sha256_hex([source, tenant, mid])
    state = hs.one("SELECT * FROM runtime_sources WHERE stream=?", (stream,))
    cursor = state["cursor"] if state else 0
    error = "missing_source"
    try:
        response = client.get(f"{url.rstrip('/')}/missions/{mid}/events", params={"sentinel_after": cursor, "sentinel_limit": _LIMIT},
                              headers={"Authorization": "Bearer " + token}, follow_redirects=False, timeout=8)
        if response.status_code in (401, 403):
            error = "revoked_source"
        if response.status_code != 200:
            raise ValueError("mission page unavailable")
        page = response.json()
        if cursor:
            prev = hs.one("SELECT projection FROM runtime_events WHERE stream=? AND sequence=?", (stream, cursor))
            if not prev or json.loads(prev["projection"])["digest"] != page["previous_digest"]:
                error = "integrity_conflict"
                raise ValueError("source prefix changed")
        return _save_page(hs, stream, source, tenant, mid, page)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError):
        with hs.transaction():
            hs.run("INSERT OR IGNORE INTO runtime_sources VALUES(?,?,?,?,0,0,?,'')", (stream, tenant, source, mid, error))
            hs.run("UPDATE runtime_sources SET status=? WHERE stream=?", (error, stream))
            _reconcile(hs, stream, error)
        return {"status": error, "cursor": cursor}


def sync():
    """Only the existing timer or explicit operator sync calls this. No source configured by default."""
    if fixture_mode.enabled() or fixture_mode.read_refusal("mission events"):
        return []
    settings = app_settings(Path(__file__).resolve().parent)
    url = settings.get("SENTINEL_MISSION_URL", "")
    tenant = settings.get("SENTINEL_MISSION_TENANT", "")
    token = settings.get("SENTINEL_MISSION_TOKEN", "")
    ids = list(dict.fromkeys(x.strip() for x in settings.get("SENTINEL_MISSION_IDS", "").split(",") if x.strip()))
    hs = history_store.get()
    if not hs.persistent:
        return [] if not url else [{"status": "configuration_unavailable"}]
    configured = bool(url and ids and len(ids) <= 32 and token and tenant)
    if not _PULL.acquire(blocking=False):
        return [{"status": "already_syncing"}]
    try:
        source = "mission-" + sha256_hex(url)[:16]
        failure = None
        discover = configured and ids == ["*"]
        if discover:
            ids = []
            try:
                _validate_source(url, token, tenant, "discovery")
                with httpx.Client(trust_env=False) as client:
                    response = client.get(url.rstrip("/") + "/missions", params={"sentinel_ids": "true"},
                                          headers={"Authorization": "Bearer " + token}, follow_redirects=False, timeout=8)
                    if response.status_code in (401, 403):
                        failure = "revoked_source"
                    if response.status_code != 200:
                        raise ValueError("mission discovery unavailable")
                    listing = response.json()
                    if (not isinstance(listing, dict) or listing.get("tenant") != tenant
                            or not isinstance(listing.get("ids"), list)):
                        raise ValueError("wrong tenant or invalid discovery response")
                    for mid in listing["ids"]:
                        _validate_source(url, token, tenant, mid)
                    ids = list(dict.fromkeys(listing["ids"]))
            except (httpx.HTTPError, ValueError, TypeError):
                failure = failure or "missing_source"
        visible = set(ids)
        if discover:
            ids = _next_batch(source, tenant, ids)
        with hs.transaction():
            for old in hs.rows("SELECT * FROM runtime_sources WHERE status='available'"):
                if (configured and old["source"] == source and old["tenant"] == tenant
                        and old["mission_id"] in visible):
                    continue
                hs.run("UPDATE runtime_sources SET status=? WHERE stream=?", (failure or "missing_source", old["stream"]))
                _reconcile(hs, old["stream"], failure or "source removed")
        if failure:
            return [{"status": failure}]
        if not url:
            return []
        if not configured:
            return [{"status": "configuration_unavailable"}]
        with httpx.Client(trust_env=False) as client:
            results = []
            for mid in ids:
                try:
                    results.append(pull(hs, client, url, token, tenant, mid))
                except ValueError:
                    results.append({"status": "configuration_unavailable"})
            return results
    finally:
        _PULL.release()


def coverage(hs, tenant=None):
    """Stored health only. This never opens a network connection."""
    return hs.rows("SELECT source,mission_id,cursor,head,status,last_success FROM runtime_sources "
                   "WHERE (? IS NULL OR tenant=?) ORDER BY source,mission_id", (tenant, tenant))
