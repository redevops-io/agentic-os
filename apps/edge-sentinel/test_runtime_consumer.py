"""Real Mission service and SQLite replay tests, using local, isolated credentials."""
import importlib
import json
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentic_os.mission import api, control_auth
from agentic_os.mission.executor import Executor
from agentic_os.mission.operator_sdk import LocalOperatorClient, Operator, capability
from agentic_os.mission.principal import principal_of_caller
from agentic_os.mission.registry import CapabilityRegistry
from agentic_os.mission.runtime import MissionRuntime
from agentic_os.mission.store import EventStore

consumer = importlib.import_module("edge-sentinel.runtime_consumer")
HistoryStore = consumer.history_store.HistoryStore


def mission(tmp_path, monkeypatch):
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", "alpha=" + token)
    monkeypatch.setenv("AGENTIC_OS_GATE_READS", "1")
    registry = CapabilityRegistry()
    op = Operator("inventory", [capability("inventory.read", lambda i: {"inventory": "available"},
                                           permissions=["inventory.read"], provides=["inventory"], outputs={"inventory": "string"})])
    registry.register(op.manifest)
    ledger = EventStore(str(tmp_path / "mission.jsonl"))
    rt = MissionRuntime(registry, Executor(LocalOperatorClient({op.name: op})), store=ledger)
    actor = principal_of_caller(control_auth.resolve_caller(None, token))
    m = rt.create_mission("inventory", tenant="alpha", principal=actor, selected_capability="inventory.read",
                          bind_selected=True, policy_refs=["inventory.read"])
    app = FastAPI()
    app.include_router(api.build_router(rt))
    return rt, m.id, TestClient(app), token


def test_real_mission_producer(tmp_path, monkeypatch):
    runtime, mid, client, token = mission(tmp_path, monkeypatch)
    runtime.run(mid)
    hs = HistoryStore(str(tmp_path / "history.db"))
    result = consumer.pull(hs, client, "http://127.0.0.1", token, "alpha", mid)
    assert result["cursor"] > 0, (result, [e.type for e in runtime.store.for_mission(mid)])
    case = hs.list_cases()["items"][0]
    projection = consumer.timeline(hs, case["case_id"])
    assert projection["items"][0]["actor"] == "requester:alpha"
    assert projection["effect_status"] != "verified"
    assert "available" not in hs.rows("SELECT content FROM evidence")[0]["content"]
    assert client.get(f"/missions/{mid}/events?sentinel_after=0").status_code == 401
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", "alpha=" + secrets.token_urlsafe(32))
    assert consumer.pull(hs, client, "http://127.0.0.1", token, "alpha", mid)["status"] == "revoked_source"
    assert "revoked_source" in consumer.timeline(hs, case["case_id"])["issues"]
    runtime.store.close()


def row(n, **changes):
    item = dict(sequence=n, ledger_sequence=n, event_time=n, schema="runtime-event/v10",
                event_id=f"e{n}", operation_id="op", target="asset", capability_id="inventory.read",
                session_id="s", relationship="root" if n == 1 else "explicit",
                parent_event_id="" if n == 1 else f"e{n-1}", clock="logical",
                event_type={1: "policy_decision", 2: "capability_invocation", 3: "tool_result"}.get(n, "verification"),
                result_status={1: "denied", 2: "attempted", 3: "completed"}.get(n, "observed"),
                digest=consumer.sha256_hex(str(n)))
    return dict(item, **changes)


def save(hs, rows, head=3, tenant="alpha"):
    return consumer._save_page(hs, "test-"+tenant, "source", tenant, "mid",
                               dict(tenant=tenant, actor="authenticated", source="mission", mission_id="mid",
                                    items=rows, head=head))


def test_replay(tmp_path):
    db = str(tmp_path / "db")
    hs = HistoryStore(db)
    assert save(hs, [row(3)])["cursor"] == 0
    cid = hs.list_cases()["items"][0]["case_id"]
    assert "gap" in consumer.timeline(hs, cid)["issues"]
    hs.db.close()
    hs = HistoryStore(db)
    assert save(hs, [row(2), row(1), row(2)])["cursor"] == 3
    view = consumer.timeline(hs, cid)
    assert view["finding_status"] == "supported"
    assert view["effect_status"] == "reported"
    assert [i["decision"] for i in view["items"]] == ["late", "late", "accepted"]
    save(hs, [row(1), row(2), row(3)])
    assert consumer.timeline(hs, cid) == view
    other = HistoryStore()
    save(other, [row(1), row(2), row(3)])
    assert other.list_cases()["items"][0]["case_id"] == cid
    assert consumer.timeline(other, cid)["evidence_refs"] == view["evidence_refs"]
    save(hs, [row(3, result_status="failed")])
    assert "integrity_conflict" in consumer.timeline(hs, cid)["issues"]
    assert len(consumer.timeline(hs, cid)["items"]) == 4
    assert len(hs.rows("SELECT * FROM runtime_revisions")) == 3


def test_fail_closed(tmp_path):
    for change in ({"parent_event_id": "stale"}, {"parent_event_id": ""}, {"event_time": 1}, {"event_time": 0.5}):
        hs = HistoryStore()
        save(hs, [row(1), row(2, **change)], head=2)
        view = consumer.timeline(hs, hs.list_cases()["items"][0]["case_id"])
        assert view["finding_status"] == "unknown"
    for key in ("target", "session_id", "operation_id", "capability_id"):
        hs = HistoryStore()
        save(hs, [row(1), row(2, **{key: "other"})], head=2)
        assert len(hs.list_cases()["items"]) == 2
        for case in hs.list_cases()["items"]:
            assert consumer.timeline(hs, case["case_id"])["finding_status"] == "unknown"


def test_atomic_rollback(monkeypatch):
    hs = HistoryStore()
    monkeypatch.setattr(hs, "sync_store", lambda st: 1/0)
    with pytest.raises(ZeroDivisionError):
        save(hs, [row(1)])
    for table in ("runtime_sources", "runtime_events", "runtime_revisions", "evidence"):
        assert not hs.rows("SELECT * FROM " + table)


def test_independent_receipt_requires_operator_binding_and_real_success():
    from agentic_os.mission.operator_sdk import verified_invocation
    hs = HistoryStore()
    evidence = [row(1, clock="ledger"), row(2, clock="ledger"),
                row(3, clock="ledger", request_id="req", receipt_id="r")]
    save(hs, evidence)
    cid = hs.list_cases()["items"][0]["case_id"]
    assert consumer.timeline(hs, cid)["effect_status"] == "reported"
    hs.run("INSERT INTO actions VALUES('req','external','inventory.read','{}','hash','EXECUTED',1,0,'','')")
    receipt = dict(receipt_id="r", request_id="req", decision_id="decision", status="SUCCEEDED", at="2026-12-28")
    def record(tenant, rid, state):
        ctx = verified_invocation.set((tenant, "mid", "op", "inventory.read"))
        try:
            hs.record_receipt(dict(receipt, receipt_id=rid), case_id="external", actor_user="runtime",
                              via="runtime", dry_run=False, verification={"state": state})
        finally:
            verified_invocation.reset(ctx)

    record("other", "r", "verified")
    save(hs, [])
    assert consumer.timeline(hs, cid)["effect_status"] == "reported"
    record("alpha", "r2", "verified")
    save(hs, [row(4, event_type="tool_result", result_status="completed", clock="ledger",
                  request_id="req", receipt_id="r2")], head=4)
    assert consumer.timeline(hs, cid)["effect_status"] == "verified"
    save(hs, [row(5, clock="ledger", result_status="failed")], head=5)
    current = consumer.timeline(hs, cid)
    assert "conflicting_readbacks" in current["issues"] and current["effect_status"] == "inconclusive"


def test_tenant_visibility_paging_purge_and_revision():
    hs = HistoryStore()
    for tenant in ("alpha", "beta"):
        save(hs, [row(1), row(2), row(3)], tenant=tenant)
    a, = hs.list_cases(tenant="alpha")["items"]
    cid = a["case_id"]
    assert hs.list_cases(tenant="beta")["items"][0]["case_id"] != cid
    assert all(i["case_id"] != cid for i in hs.history(tenant="beta")["items"])
    assert all(i["case_id"] != cid for i in hs.changes(tenant="beta")["items"])
    first = consumer.timeline(hs, cid, limit=1)
    second = consumer.timeline(hs, cid, first["next_cursor"], limit=1)
    assert second["items"][0]["sequence"] == 2
    hs.run("DELETE FROM evidence WHERE artifact_id=?", (first["items"][0]["evidence_id"],))
    assert "purged" in consumer.timeline(hs, cid)["issues"]
    save(hs, [row(1), row(2), row(3)])
    assert "purged" in consumer.timeline(hs, cid)["issues"]
    with pytest.raises(ValueError):
        consumer.timeline(hs, cid, first["next_cursor"])


def test_read_scope_and_no_write(monkeypatch):
    module = importlib.import_module("edge-sentinel.api_v1")
    identity = importlib.import_module("edge-sentinel.identity")
    hs = HistoryStore()
    save(hs, [row(1), row(2), row(3)])
    cid = hs.list_cases()["items"][0]["case_id"]
    monkeypatch.setattr(module, "_hs", lambda: hs)
    scoped = identity.Principal("service", "service", extra={"tenant":"alpha"})
    unrelated = identity.Principal("service", "service", extra={"tenant":"beta"})
    count = hs.db.total_changes
    for _ in range(2):
        detail = module.case(cid, p=scoped)
        assert not detail["actions_detail"] and detail["runtime_timeline"]["revision"] == 1
        eid = detail["runtime_timeline"]["items"][0]["evidence_id"]
        assert module.evidence(cid, eid, scoped).status_code == 200
        with pytest.raises(module.ApiError):
            module.case(cid, p=unrelated)
        with pytest.raises(module.ApiError):
            module.evidence(cid, eid, unrelated)
    assert hs.db.total_changes == count


def test_envelope_retry_across_ledger_positions(tmp_path, monkeypatch):
    runtime, mid, client, token = mission(tmp_path, monkeypatch)
    envelope = dict(schema_version="runtime-event/v10", mission_id=mid, payload={"operation_id": "op"},
                    timestamp=1, event_type="tool_result", event_id="repeat", result_status="completed",
                    capability_id="inventory.read")
    hs = HistoryStore()
    for payload in [envelope, envelope, dict(envelope, result_status="failed")]:
        runtime.store.append("RuntimeEvent", mid, payload)
    assert consumer.pull(hs, client, "http://127.0.0.1", token, "alpha", mid)["head"] == 2
    assert [r["decision"] for r in hs.rows("SELECT * FROM runtime_events")] == ["conflict"] * 2
    runtime.store.close()


def test_removed_source_downgrades_prior_assessment(tmp_path, monkeypatch):
    hs = HistoryStore(str(tmp_path / "history.db"))
    save(hs, [row(1), row(2), row(3)])
    cid = hs.list_cases()["items"][0]["case_id"]
    monkeypatch.setattr(consumer.history_store, "get", lambda: hs)
    monkeypatch.setattr(consumer, "app_settings", lambda path: {})
    monkeypatch.setattr(consumer.fixture_mode, "enabled", lambda: False)
    monkeypatch.setattr(consumer.fixture_mode, "read_refusal", lambda _: None)
    assert consumer.sync() == []
    assert "missing_source" in consumer.timeline(hs, cid)["issues"]


def test_live_discovery_continues_across_new_missions(tmp_path, monkeypatch):
    rt, first, client, token = mission(tmp_path, monkeypatch)
    rt.run(first)
    hs = HistoryStore(str(tmp_path / "live.db"))
    settings = dict(SENTINEL_MISSION_URL="http://127.0.0.1", SENTINEL_MISSION_IDS="*",
                    SENTINEL_MISSION_TENANT="alpha", SENTINEL_MISSION_TOKEN=token)
    monkeypatch.setattr(consumer.history_store, "get", lambda: hs)
    monkeypatch.setattr(consumer, "app_settings", lambda path: settings)
    monkeypatch.setattr(consumer.fixture_mode, "enabled", lambda: False)
    monkeypatch.setattr(consumer.fixture_mode, "read_refusal", lambda _: None)
    monkeypatch.setattr(consumer.httpx, "Client", lambda **kw: TestClient(client.app))
    assert consumer.sync()[0]["cursor"] == 2
    second = rt.create_mission("inventory again", tenant="alpha",
                               principal=principal_of_caller(control_auth.resolve_caller(None, token)),
                               selected_capability="inventory.read", bind_selected=True, policy_refs=["inventory.read"])
    rt.run(second.id)
    assert len(consumer.sync()) == 2
    consumer.sync()
    assert len(hs.rows("SELECT * FROM runtime_events")) == 4
    settings["SENTINEL_MISSION_TENANT"] = "other"
    assert consumer.sync() == [{"status": "missing_source"}]
    settings["SENTINEL_MISSION_TENANT"] = "alpha"
    settings["SENTINEL_MISSION_TOKEN"] = "expired"
    assert consumer.sync() == [{"status": "revoked_source"}]
    rt.store.close()


def test_discovery_rotates_even_if_entire_first_batch_fails():
    ids = [f"mission_{i:03}" for i in range(65)]
    batches = [consumer._next_batch("test", "alpha", ids) for _ in range(3)]
    assert all(len(batch) == 32 for batch in batches)
    assert set().union(*batches) == set(ids)
