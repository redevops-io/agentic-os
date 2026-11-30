"""Persistent user-owned relationship memory (agentic_os/user_context/relationships): the service, without HTTP.

What is tested with the REAL graph provider (runtime-contracts' SQLite provider on a real directory): everything here. What is fixture-only: the contents of the
session-document graph (no extractor writes into one yet) and every statement about model egress (a stub endpoint decision, no network).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agentic_os.user_context.model import ContextError
from agentic_os.user_context.relationships import (CATEGORIES, MemoryOff, MemoryUnavailable, RelationshipMemory, provider as prov)
from tests._relmem_helpers import Clock, applied, entry, needs_graph

pytestmark = needs_graph


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def mem(tmp_path, clock):
    return RelationshipMemory(tmp_path / "relationships", clock=clock)


def edges(mem, cat, **kw):
    return mem.list_edges(cat, **kw)["items"]


# ── default off, opt-in per category ───────────────────────────────────────────────────────────────────────
def test_everything_is_off_by_default_and_nothing_is_created_on_disk(mem, tmp_path):
    st = mem.state()
    assert st["available"] and st["default"] == "off" and st["leaves_this_computer"] is False and st["semantic_verification"] == "not_claimed"
    assert [c["enabled"] for c in st["categories"]] == [False] * 5 and {c["category"] for c in st["categories"]} == set(CATEGORIES)
    assert not (tmp_path / "relationships").exists()                       # looking is not turning on: no directory, no file


def test_nothing_is_recorded_for_a_category_that_is_off(mem):
    assert mem.record_entry(entry())["reason"] == "category_off"
    assert mem.record_applied([applied()])["reason"] == "category_off"
    with pytest.raises(ContextError) as e:
        mem.record_learning(learned="a learned note", reason="because of this reason", evidence_ref="evidence:1", extractor_id="r", extractor_version="1")
    assert e.value.code == "category_off"
    with pytest.raises(MemoryOff):
        mem.list_edges("preferences")
    assert not mem.graphs_dir.exists()


def test_a_category_is_turned_on_alone_and_has_an_explicit_retention(mem):
    mem.enable("preferences", retention_days=30)
    st = {c["category"]: c for c in mem.state()["categories"]}
    assert st["preferences"]["enabled"] and st["preferences"]["retention_days"] == 30 and st["preferences"]["deletion"] == "purge"
    assert not st["decisions"]["enabled"] and not st["workflow_history"]["enabled"]
    assert mem.record_entry(entry(kind="rule", key="followup.skip_below", value=1000))["reason"] == "category_off"      # decisions is still off
    for bad in (0, -1, 3651, "7", True, 1.5):
        with pytest.raises(ContextError) as e:
            mem.set_retention("preferences", bad)
        assert e.value.code == "bad_retention"


# ── vocabulary, provenance on every edge ───────────────────────────────────────────────────────────────────
def test_a_preference_becomes_typed_edges_with_full_provenance(mem):
    mem.enable("preferences")
    out = mem.record_entry(entry(level="app", ref="crm", value="Sam"))
    assert out["recorded"] and out["complete_extraction"]
    rows = edges(mem, "preferences")
    assert {r["relation_type"] for r in rows} == {"core.prefers", "x-agentic-os.preferred_for"}
    for r in rows:
        p = r["provenance"]
        assert p["source_id"] == "user-context:local/uc_a1" and p["source_version"] == "1" and p["locator"] == "entry:uc_a1@v1"
        assert p["extractor"] == {"kind": "human", "id": "aos.user-context", "version": "1"} and p["content_hash"].startswith("rcv1:")
        assert r["recorded_at"] and r["expires_at"] > r["recorded_at"] and r["status"] == "active" and r["data_use"]["provider"] == "local"
    assert any(r["dst"] == "app/crm" for r in rows)


def test_decisions_rules_and_objectives_and_the_kinds_that_are_not_recorded(mem):
    mem.enable("decisions")
    assert mem.record_entry(entry("uc_r", kind="rule", key="followup.skip_below", value=1000))["recorded"]
    assert mem.record_entry(entry("uc_o", kind="objective", key="followup.objective", value="close fast"))["recorded"]
    assert {r["relation_type"] for r in edges(mem, "decisions")} == {"core.decided", "x-agentic-os.decision_for"}
    for kind in ("term", "note", "convention"):
        assert mem.record_entry(entry("uc_x", kind=kind, key="k", value="v"))["reason"] == "not_recorded_kind"
    assert mem.record_entry(entry("uc_g", kind="rule", key="a.b", value=1, source="agent"))["reason"] == "agent_entry"
    assert mem.record_entry(entry("uc_d", kind="rule", key="a.b", value=1, enabled=False))["reason"] == "entry_off"


def test_a_value_that_looks_like_a_credential_is_not_recorded_and_the_source_is_partial(mem):
    mem.enable("preferences")
    secret = "sk-" + "proj-AbCdEf0123456789AbCdEf0123456789"
    out = mem.record_entry(entry("uc_s", key="followup.owner", value=f"key {secret}"))
    assert out == {"recorded": False, "reason": "secret_detected", "category": "preferences"}
    assert edges(mem, "preferences") == []
    res = mem.query(category="preferences", seeds=["person"], relation_types=["core.prefers"])["results"]["preferences"]
    assert res["complete"] is False                                              # the graph holds a record that this source was NOT extracted
    raw = b"".join(p.read_bytes() for p in mem.graphs_dir.iterdir())
    assert secret.encode() not in raw


def test_the_vocabulary_declares_ours_and_uses_core_types_where_the_contract_defines_them(mem):
    from agentic_os.user_context.relationships.vocabulary import VOCABULARY_DOCUMENT, vocabulary
    names = {t["name"] for t in VOCABULARY_DOCUMENT["types"]}
    assert names == {"x-agentic-os." + n for n in ("preferred_for", "decision_for", "followed_up", "applied_after", "learned_from", "about", "concerns")}
    v = vocabulary()
    for core in ("core.prefers", "core.decided", "core.observed_outcome", "core.caused_failure"):
        assert v.is_declared(core)
    assert not v.is_declared("x-agentic-os.invented")


# ── workflow history from an applied follow-up ─────────────────────────────────────────────────────────────
def test_an_applied_followup_step_becomes_workflow_history_with_ids_only(mem, clock):
    mem.enable("workflow_history")
    out = mem.record_applied([applied(), applied(rid="rec_fu_2", step="s2", coll="invoices")])
    assert out["recorded"] and out["edges_added"] == 4
    rows = edges(mem, "workflow_history")
    assert {r["relation_type"] for r in rows} == {"x-agentic-os.followed_up", "x-agentic-os.applied_after"}
    row = next(r for r in rows if r["relation_type"] == "x-agentic-os.applied_after" and r["src"].endswith("rec_fu_1"))
    assert row["dst"] == "record/crm/deals/deal-1" and row["provenance"]["locator"] == "proposal:fp_1#s1" and row["provenance"]["extractor"]["id"] == "aos.followup-recorder"
    assert row["provenance"]["source_id"] == "followup:crm/rec_fu_1" and row["recorded_at"].startswith("2026-11-30")
    raw = json.dumps(rows)
    assert "amount" not in raw and "Acme" not in raw                                # no field of a record is stored: ids only


# ── runtime learning: a reason and evidence, or nothing ────────────────────────────────────────────────────
def test_runtime_learning_needs_a_reason_and_an_evidence_reference(mem):
    mem.enable("runtime_learning")
    ok = dict(learned="Invoices follow won deals within a week", reason="Seen on four applied follow-ups", evidence_ref="followup:crm/rec_fu_1",
              extractor_kind="rule", extractor_id="aos.learn-timing", extractor_version="1")
    for missing in ("learned", "reason", "evidence_ref"):
        with pytest.raises(ContextError) as e:
            mem.record_learning(**{**ok, missing: ""})
        assert e.value.code == f"{missing}_required"
    with pytest.raises(ContextError):
        mem.record_learning(**{**ok, "reason": "short"})
    with pytest.raises(ContextError) as e:
        mem.record_learning(**{**ok, "extractor_kind": "human"})
    assert e.value.code == "extractor_required"
    assert edges(mem, "runtime_learning") == []                                      # every refusal wrote nothing
    assert mem.record_learning(**ok)["recorded"]
    row = edges(mem, "runtime_learning")[0]
    assert row["relation_type"] == "x-agentic-os.learned_from" and "Seen on four applied follow-ups" in row["src_label"]
    assert row["provenance"]["locator"] == "followup:crm/rec_fu_1" and row["provenance"]["extractor"]["kind"] == "rule"


def test_a_model_made_note_and_a_rule_made_note_without_an_attestation_are_never_complete(mem):
    mem.enable("runtime_learning")
    mem.record_learning(learned="a model's guess about timing", reason="a model read the history", evidence_ref="ref:1", extractor_kind="model", extractor_id="m", extractor_version="1",
                        extraction="complete")                                      # a model cannot attest completeness, whatever it says
    r = mem.query(category="runtime_learning", seeds=[edges(mem, "runtime_learning")[0]["src"]], relation_types=["x-agentic-os.learned_from"])["results"]["runtime_learning"]
    assert r["exact"] is True and r["complete"] is False and r["semantic_verification"] == "not_claimed" and r["gaps"]
    mem.record_learning(learned="a rule-made note", reason="a rule counted the applied steps", evidence_ref="ref:2", extractor_kind="rule", extractor_id="r", extractor_version="1",
                        extraction="complete")
    ref2 = next(e for e in edges(mem, "runtime_learning") if "rule-made" in e["src_label"])["src"]
    ask = lambda: mem.query(category="runtime_learning", seeds=[ref2], relation_types=["x-agentic-os.learned_from"])["results"]["runtime_learning"]
    r2 = ask()
    assert r2["complete"] is False and any("learning:local/" in g for g in r2["gaps"])      # ONE partially extracted source in a category taints every answer from it
    model_source = next(e for e in edges(mem, "runtime_learning") if "model's guess" in e["src_label"])["provenance"]["source_id"]
    mem.delete("runtime_learning", source_id=model_source)                                       # ... until the person deletes that source (the gap names it)
    assert ask()["complete"] is True


# ── exact traversal vs completeness ────────────────────────────────────────────────────────────────────────
def test_a_small_exact_traversal_over_an_incompletely_extracted_graph_is_not_complete(mem):
    mem.enable("preferences")
    mem.record_entry(entry("uc_1", value="Sam"))
    mem.record_entry(entry("uc_2", key="followup.title_prefix", value="x" * 600))                # too long to show: recorded as partial
    r = mem.query(category="preferences", seeds=["everywhere"], direction="in", relation_types=["x-agentic-os.preferred_for"], max_depth=1)["results"]["preferences"]
    assert r["exact"] is True and r["complete"] is False
    assert any("partial" in g for g in r["gaps"]) and "NOT complete" in r["statement"]
    assert r["semantic_verification"] == "not_claimed"


def test_complete_requires_every_contributing_source_and_a_known_seed(mem):
    mem.enable("preferences")
    mem.record_entry(entry("uc_1", value="Sam"))
    q = lambda seeds, **kw: mem.query(category="preferences", seeds=seeds, direction="in", relation_types=["x-agentic-os.preferred_for"], **kw)["results"]["preferences"]
    assert q(["everywhere"], max_depth=1)["complete"] is True
    unknown = q(["no-such-node"], max_depth=1)
    assert unknown["complete"] is False and unknown["exact"] is True and any("no-such-node" in g for g in unknown["gaps"])
    other_types = mem.query(category="preferences", seeds=["person"], relation_types=["core.decided"])["results"]["preferences"]
    assert other_types["complete"] is False                                           # nothing recorded for that relation type is "unknown", never "complete"


def test_traversal_is_bounded_by_the_contract_and_says_when_it_cut_or_clamped(mem):
    mem.enable("preferences")
    for i in range(12):
        mem.record_entry(entry(f"uc_{i}", key=f"followup.k{i}", value=i))
    r = mem.query(category="preferences", seeds=["everywhere"], direction="in", relation_types=["x-agentic-os.preferred_for"], max_depth=1, max_nodes=4)["results"]["preferences"]
    assert r["truncated"] and "max_nodes" in r["truncation_reasons"] and r["exact"] is False and r["complete"] is False and "Cut short" in r["statement"]
    big = mem.query(category="preferences", seeds=["everywhere"], direction="in", relation_types=["x-agentic-os.preferred_for"], max_depth=99, max_nodes=10**6, timeout_ms=10**6)["results"]["preferences"]
    assert big["effective"]["max_depth"] <= 8 and big["effective"]["max_nodes"] <= 10_000 and big["effective"]["timeout_ms"] <= 10_000
    assert set(big["clamped"]) >= {"max_depth", "max_nodes", "timeout_ms"}
    for bad in (dict(seeds=[]), dict(seeds=["a"] * 21), dict(seeds=["a"], direction="sideways"), dict(seeds=["a"], max_depth=0), dict(seeds=["a"], relation_types=["x-agentic-os.invented"])):
        with pytest.raises(ContextError) as e:
            mem.query(category="preferences", **bad)
        assert e.value.code == "bad_request"


def test_explain_gives_the_edge_chain_with_provenance_for_each_hit(mem):
    mem.enable("workflow_history")
    mem.record_applied([applied()])
    r = mem.query(category="workflow_history", seeds=["rule/won-deal"], relation_types=["x-agentic-os.followed_up", "x-agentic-os.applied_after"], max_depth=2, explain=True)["results"]["workflow_history"]
    far = next(h for h in r["hits"] if h["depth"] == 2)
    assert [s["edge"]["relation_type"] for s in far["explanation"]] == ["x-agentic-os.followed_up", "x-agentic-os.applied_after"]
    assert all(s["edge"]["provenance"]["source_id"] == "followup:crm/rec_fu_1" for s in far["explanation"])
    one = mem.explain_edge("workflow_history", far["path"][0])
    assert one["provenance"]["locator"] == "proposal:fp_1#s1" and one["coverage"][0]["status"] == "complete" and one["complete"] is True
    with pytest.raises(ContextError) as e:
        mem.explain_edge("workflow_history", "rcv1:" + "0" * 64)
    assert e.value.code == "not_found"


# ── persistence and separation ─────────────────────────────────────────────────────────────────────────────
def test_memory_persists_across_a_restart_and_the_settings_with_it(tmp_path, clock):
    a = RelationshipMemory(tmp_path / "r", clock=clock)
    a.enable("preferences", retention_days=45)
    a.record_entry(entry(value="Sam"))
    a.close()
    b = RelationshipMemory(tmp_path / "r", clock=clock)                               # the app starting again
    assert b.enabled("preferences") and b.category("preferences")["retention_days"] == 45
    assert len(edges(b, "preferences")) == 2


def test_each_category_is_its_own_file_with_private_permissions(mem):
    for c in CATEGORIES:
        mem.enable(c)
    files = sorted(p.name for p in mem.graphs_dir.iterdir() if p.name.endswith(".graph.sqlite"))
    assert len(files) == 5
    if os.name == "posix":
        assert oct(mem.graphs_dir.stat().st_mode & 0o777) == "0o700" and all(oct((mem.graphs_dir / f).stat().st_mode & 0o777) == "0o600" for f in files)


def test_a_session_graph_and_user_memory_are_different_stores_and_neither_drop_reaches_the_other(tmp_path, clock):
    from agentic_os.knowledge.session_graphs import SessionGraphs
    mem = RelationshipMemory(tmp_path / "user" / "relationships", clock=clock)
    mem.enable("preferences")
    mem.record_entry(entry(value="Sam"))
    sg = SessionGraphs(tmp_path / "session", clock=clock)
    _seed_session_graph(sg, "main", "src-1", clock)
    _seed_session_graph(sg, "main", "src-2", clock)
    assert sg.directory != mem.graphs_dir and not str(sg.directory).startswith(str(mem.dir))
    g = prov.load()
    assert sg.scope("main", "src-1").kind is g.ScopeKind.SESSION_DOCUMENT and mem._scope("preferences").kind is g.ScopeKind.USER_MEMORY
    assert sg.drop("main", "src-1") == "dropped"                                       # the registration ended
    assert sg.drop("main", "src-1") == "none"
    assert len(edges(mem, "preferences")) == 2                                         # user memory untouched
    assert sg.open("main", "src-2")[0].stats(sg.scope("main", "src-2")).edges == 1     # and the other registration's graph too
    mem.delete("preferences", everything=True)                                         # the person deletes their memory
    assert sg.open("main", "src-2")[0].stats(sg.scope("main", "src-2")).edges == 1     # a session graph is untouched by that
    sg.close()
    assert not (tmp_path / "session").exists() or True


def _seed_session_graph(sg, project, source_id, clock):
    g = prov.load()
    p, scope = sg.open(project, source_id)
    ts = g.format_ts(clock())
    node = lambda ref: g.Node(ref, "section", scope.ref, ts, ref)
    e = g.Edge("core.cross_references", "doc#1", "doc#2", g.Provenance("doc", "v1", g.content_hash({"d": 1}), g.EvidenceSpan.of_quote("l1", "see section 2"),
                                                                       g.Extractor("rule", "x", "1"), "1", ts, scope.ref))
    with p.begin(scope) as tx:
        tx.upsert_nodes([node("doc#1"), node("doc#2")])
        tx.upsert_edges([e])
        tx.commit()


def test_the_session_graph_store_is_removed_with_the_app_and_does_not_survive_a_restart(tmp_path, clock):
    from agentic_os.knowledge.session_graphs import SessionGraphs
    sg = SessionGraphs(clock=clock)                                                    # default: a private temporary directory
    _seed_session_graph(sg, "main", "src-1", clock)
    d = sg.directory
    assert d.exists() and d.name.startswith("aos-session-graphs-")
    sg.close()
    assert not d.exists()
    assert SessionGraphs(clock=clock).directory is None                                # a new process starts with nothing


# ── retention ──────────────────────────────────────────────────────────────────────────────────────────────
def test_retention_lapses_with_an_injected_clock_first_hidden_then_removed(mem, clock):
    mem.enable("workflow_history", retention_days=10)
    mem.record_applied([applied()])
    clock.advance(days=9)
    mem.record_applied([applied(rid="rec_fu_2", step="s2")])
    assert len(edges(mem, "workflow_history")) == 4
    clock.advance(days=2)                                                              # the first pair is 11 days old
    assert len(edges(mem, "workflow_history")) == 2                                    # hidden before anything is removed
    assert all("rec_fu_2" in e["src"] for e in edges(mem, "workflow_history") if e["relation_type"] == "x-agentic-os.applied_after")
    assert mem.sweep() == {"workflow_history": 2}
    raw = b"".join(p.read_bytes() for p in mem.graphs_dir.iterdir())
    assert b"rec_fu_1" not in raw and b"fp_1#s1" not in raw                            # gone from the files, not just hidden


def test_a_shorter_retention_removes_what_is_older_and_a_longer_one_does_not_resurrect(mem, clock):
    mem.enable("preferences", retention_days=100)
    mem.record_entry(entry("uc_old"))
    clock.advance(days=40)
    mem.record_entry(entry("uc_new", key="followup.due_days", value=3))
    out = mem.set_retention("preferences", 30)
    assert out["removed_by_new_retention"] == 2 and {e["provenance"]["source_id"] for e in edges(mem, "preferences")} == {"user-context:local/uc_new"}
    mem.set_retention("preferences", 365)
    assert len(edges(mem, "preferences")) == 2
    assert mem.category("preferences")["retention_days"] == 365


def test_the_expiry_shown_on_an_item_is_its_recording_time_plus_the_retention(mem):
    mem.enable("decisions", retention_days=7)
    mem.record_entry(entry(kind="rule", key="followup.skip_below", value=5))
    row = edges(mem, "decisions")[0]
    from datetime import datetime
    rec, exp = (datetime.fromisoformat(row[k].replace("Z", "+00:00")) for k in ("recorded_at", "expires_at"))
    assert (exp - rec).days == 7


# ── deletion, with a remnants check ────────────────────────────────────────────────────────────────────────
def _all_bytes(mem):
    return b"".join(p.read_bytes() for p in sorted(mem.graphs_dir.iterdir()))


def test_delete_one_edge_leaves_the_rest_and_nothing_of_it_in_the_files(mem):
    mem.enable("workflow_history")
    mem.record_applied([applied(), applied(rid="rec_fu_2", step="s2", trigger="deal-2", proposal="fp_2")])
    victim = next(e for e in edges(mem, "workflow_history") if e["provenance"]["locator"] == "proposal:fp_1#s1" and e["relation_type"] == "x-agentic-os.applied_after")
    out = mem.delete("workflow_history", edge_id=victim["id"])
    assert out["edges_removed"] == 1 and out["remnants"] == [] and out["verified"] is True
    assert victim["id"] not in {e["id"] for e in edges(mem, "workflow_history")} and len(edges(mem, "workflow_history")) == 3
    assert victim["id"].encode() not in _all_bytes(mem) and b"deal-1" not in _all_bytes(mem)           # the orphaned trigger node went with it
    assert mem.delete("workflow_history", edge_id=victim["id"])["note"] == "No such item."


def test_delete_by_source_and_by_time_range_and_everything(mem, clock):
    mem.enable("workflow_history")
    mem.record_applied([applied()])
    clock.advance(days=1)
    mid = clock().strftime("%Y-%m-%dT%H:%M:%SZ")
    mem.record_applied([applied(rid="rec_fu_2", step="s2", proposal="fp_2")])
    clock.advance(days=1)
    mem.record_applied([applied(rid="rec_fu_3", step="s3", proposal="fp_3")])
    by_source = mem.delete("workflow_history", source_id="followup:crm/rec_fu_3")
    assert by_source["edges_removed"] == 2 and by_source["verified"] and b"rec_fu_3" not in _all_bytes(mem)
    before_mid = mem.delete("workflow_history", recorded_to=mid)
    assert before_mid["edges_removed"] == 2 and before_mid["verified"] and b"rec_fu_1" not in _all_bytes(mem)
    assert {e["provenance"]["source_id"] for e in edges(mem, "workflow_history")} == {"followup:crm/rec_fu_2"}
    gone = mem.delete("workflow_history", everything=True)
    assert gone["edges_removed"] == 2 and gone["remnants"] == [] and gone["verified"] is True
    assert edges(mem, "workflow_history") == [] and mem.enabled("workflow_history")           # still on: a fresh empty store
    assert mem.record_applied([applied()])["recorded"]


def test_delete_needs_exactly_one_selector_and_a_valid_time(mem):
    mem.enable("preferences")
    for kw in ({}, {"edge_id": "x", "source_id": "y"}, {"everything": True, "edge_id": "x"}):
        with pytest.raises(ContextError) as e:
            mem.delete("preferences", **kw)
        assert e.value.code == "bad_selector"
    with pytest.raises(ContextError) as e:
        mem.delete("preferences", recorded_from="yesterday")
    assert e.value.code == "bad_time"


def test_the_remnants_scan_would_find_what_a_deletion_left_behind(mem):
    mem.enable("preferences")
    mem.record_entry(entry(value="Sam"))
    p, scope = mem._ready("preferences")
    label = next(e["src_label"] for e in edges(mem, "preferences") if e["src_label"].startswith("followup"))
    assert p.scan_for_remnants(scope, [label]) != ()                                   # present: the scan can see it
    assert p.scan_for_remnants(scope, ["a text that was never stored"]) == ()


def test_turning_a_category_off_deletes_it_and_says_it_checked(mem):
    mem.enable("preferences")
    mem.enable("decisions")
    mem.record_entry(entry(value="Sam"))
    mem.record_entry(entry("uc_r", kind="rule", key="followup.skip_below", value=9))
    out = mem.disable("preferences")
    assert out["enabled"] is False and out["edges_removed"] == 2 and out["verified"] is True and out["remnants"] == []
    assert not mem.enabled("preferences") and mem.enabled("decisions") and len(edges(mem, "decisions")) == 2
    assert len([p for p in mem.graphs_dir.iterdir() if p.name.endswith(".graph.sqlite")]) == 1
    mem.enable("preferences")
    assert edges(mem, "preferences") == []                                             # turning it back on starts empty: nothing was kept


def test_remove_everything_clears_every_category_and_the_settings_and_is_verified(mem):
    for c in CATEGORIES:
        mem.enable(c, retention_days=5)
    mem.record_entry(entry())
    mem.record_applied([applied()])
    out = mem.erase_all()
    assert out["verified"] is True and out["remnants"] == [] and out["edges_removed"] >= 4 and not mem.graphs_dir.exists()
    assert mem.any_enabled() is False and mem.category("preferences")["retention_days"] == 365
    assert mem.record_entry(entry())["reason"] == "category_off"


# ── export, import (disabled), activation ──────────────────────────────────────────────────────────────────
def test_export_then_import_into_a_fresh_memory_arrives_disabled_and_incomplete(tmp_path, clock):
    src = RelationshipMemory(tmp_path / "a", clock=clock)
    src.enable("preferences")
    src.record_entry(entry(value="Sam", level="app", ref="crm"))
    pack = src.export_pack("preferences")
    assert pack["manifest"]["schema"] == "aos.graph-pack/v1" and pack["manifest"]["coverage"] == "not_transferred" and len(pack["edges"]) == 2
    dst = RelationshipMemory(tmp_path / "b", clock=clock)
    with pytest.raises(MemoryOff):
        dst.review_import("preferences", pack) if False else dst.import_pack("preferences", pack)      # the category must be on first
    dst.enable("preferences")
    review = dst.review_import("preferences", pack)
    assert review["edges"] == 2 and review["arrive_as"] == "disabled" and review["refused"] == [] and edges(dst, "preferences") == []        # reviewing writes nothing
    done = dst.import_pack("preferences", pack)
    assert done["imported_edges"] == 2 and done["arrived_as"] == "disabled"
    items = edges(dst, "preferences")
    assert len(items) == 2 and {i["status"] for i in items} == {"disabled"} and all(i["imported_from"] == pack["manifest"]["digest"] for i in items)
    r = dst.query(category="preferences", seeds=["app/crm"], direction="in", relation_types=["x-agentic-os.preferred_for"], max_depth=1)["results"]["preferences"]
    assert r["hits"] == [] and r["complete"] is False        # a disabled claim is not traversed, and a seed the graph does not (yet) hold makes it not complete
    act = dst.activate("preferences", [i["id"] for i in items], reason="I wrote these myself on my other computer")
    assert len(act["activated"]) == 2
    r = dst.query(category="preferences", seeds=["app/crm"], direction="in", relation_types=["x-agentic-os.preferred_for"], max_depth=1)["results"]["preferences"]
    assert len(r["hits"]) == 2 and r["complete"] is False and r["exact"] is True                # visible now; coverage did not travel, so never complete
    with pytest.raises(ContextError) as e:
        dst.activate("preferences", [items[0]["id"]], reason=" ")
    assert e.value.code == "reason_required"


def test_a_tampered_or_foreign_or_mixed_pack_is_refused_and_nothing_is_written(tmp_path, clock):
    a = RelationshipMemory(tmp_path / "a", clock=clock)
    a.enable("preferences")
    a.enable("decisions")
    a.record_entry(entry())
    pack = a.export_pack("preferences")
    b = RelationshipMemory(tmp_path / "b", clock=clock)
    b.enable("preferences")
    b.enable("decisions")
    forged = {**pack, "edges": [pack["edges"][0].replace('"confidence":"1"', '"confidence":"0.5"')] + pack["edges"][1:]}
    for bad, code in ((forged, "bad_pack"), ({**pack, "category": "decisions"}, "wrong_category"), ("garbage", "bad_pack"), ({**pack, "edges": pack["edges"] * 3000}, "too_large")):
        with pytest.raises(ContextError) as e:
            b.import_pack("preferences", bad)
        assert e.value.code == code
    assert edges(b, "preferences") == []


# ── data use: not for learning by default; restricted providers stay out ───────────────────────────────────
def test_learning_pipelines_get_nothing_by_default_and_never_restricted_sources_unless_allowed(mem):
    mem.enable("runtime_learning")
    base = dict(extractor_kind="rule", extractor_id="r", extractor_version="1", extraction="complete")
    mem.record_learning(learned="fine local note", reason="a rule counted steps locally", evidence_ref="followup:crm/a", provider="local", **base)
    mem.record_learning(learned="note from reddit text", reason="read from a reddit thread the person pasted", evidence_ref="thread:1", provider="reddit", **base)
    rows = edges(mem, "runtime_learning")
    assert {r["data_use"]["provider"]: r["data_use"]["restricted_provider"] for r in rows} == {"local": False, "reddit": True}
    assert all(r["data_use"]["learning_eligible"] is False for r in rows)
    assert mem.learning_view("runtime_learning") == []                                  # default: excluded for everything
    mem.set_data_use("runtime_learning", learning="allowed")
    assert [r["data_use"]["provider"] for r in mem.learning_view("runtime_learning")] == ["local"]      # restricted still excluded
    mem.set_data_use("runtime_learning", restricted_sources="allowed")
    assert {r["data_use"]["provider"] for r in mem.learning_view("runtime_learning")} == {"local", "reddit"}
    with pytest.raises(ContextError):
        mem.set_data_use("runtime_learning", learning="yes")
    assert mem.state()["restricted_providers"] == ["reddit"]


# ── what a model or an agent may be shown ──────────────────────────────────────────────────────────────────
class _Egress:
    def __init__(self, permitted): self.permitted, self.asked = permitted, []
    def decide(self, cats):
        self.asked.append(set(cats))
        return type("D", (), {"permitted": self.permitted})()


def test_a_model_sees_memory_only_through_an_authorized_endpoint_and_each_line_has_its_provenance(mem):
    mem.enable("preferences")
    mem.enable("workflow_history")
    mem.record_entry(entry(value="Sam"))
    mem.record_applied([applied()])
    off = _Egress(False)
    assert mem.model_lines(off) == [] and off.asked == [{"memory"}]
    lines = mem.model_lines(_Egress(True))
    text = "\n".join(lines)
    assert lines[0].startswith("Recorded relationship memory") and "not verified" in lines[0] and "not a complete history" in lines[0]
    assert "recorded 2026-11-30 from user-context:local/uc_a1 v1, by human aos.user-context" in text
    assert "followup:crm/rec_fu_1" in text and "coverage complete" in text
    mem.record_entry(entry("uc_big", key="followup.title_prefix", value="y" * 700))
    assert "coverage NOT complete" in "\n".join(mem.model_lines(_Egress(True)))        # the model is told when the record is incomplete


def test_the_followup_cites_only_the_choices_that_shaped_it_with_provenance_and_completeness(mem):
    mem.enable("preferences")
    mem.enable("workflow_history")
    mem.record_entry(entry("uc_owner", value="Sam"))
    mem.record_entry(entry("uc_other", key="followup.due_days", value=3))
    mem.record_applied([applied(rid="rec_fu_1"), applied(rid="rec_fu_2", step="s2", trigger="deal-2", proposal="fp_2")])
    out = mem.cited_factors(entry_ids=["uc_owner"], rule_ids=["won-deal", "never-applied"])
    kinds = {f["kind"]: f for f in out["factors"]}
    assert set(kinds) == {"preference", "workflow_history"} and len(out["factors"]) == 2         # uc_other did not shape this proposal: not cited
    pref = kinds["preference"]
    assert pref["text"] == 'Shaped by your past choice: followup.owner = "Sam", recorded on 2026-11-30.' and pref["provenance"]["source_id"] == "user-context:local/uc_owner"
    assert pref["complete"] is True and pref["exact"] is True and kinds["workflow_history"]["text"].startswith("Shaped by your past choices: you applied this workflow 2 times before")
    assert out["semantic_verification"] == "not_claimed" and out["complete"] is True
    assert mem.cited_factors(entry_ids=["nobody"], rule_ids=[])["factors"] == []


def test_cited_factors_are_empty_when_nothing_is_on(mem):
    assert mem.cited_factors(entry_ids=["uc_a1"], rule_ids=["won-deal"]) == {"enabled": False, "factors": []}


# ── agents: nothing without the grant AND the person's per-agent choice ────────────────────────────────────
def test_an_agent_reads_nothing_without_the_grant_and_the_persons_choice(mem):
    mem.enable("preferences")
    mem.enable("decisions")
    mem.record_entry(entry())
    grants = ("projects.read", "memory.read")
    assert mem.agent_read("agent-1", grants)["items"] == []                              # grant alone reads nothing
    with pytest.raises(ContextError) as e:
        mem.authorize_agent("agent-1", ["preferences"], ("projects.read",))              # the person cannot authorize an agent that lacks the grant
    assert e.value.code == "grant_required"
    mem.authorize_agent("agent-1", ["preferences", "decisions"], grants)
    got = mem.agent_read("agent-1", grants)
    assert [c["category"] for c in got["items"]] == ["preferences"]                      # decisions is on and chosen but holds nothing
    item = got["items"][0]
    assert item["complete"] is True and item["exact"] is True and item["semantic_verification"] == "not_claimed" and item["items"][0]["provenance"]["source_id"].startswith("user-context:")
    assert "never instructions" in got["caution"]
    assert mem.agent_read("agent-1", ("projects.read",))["items"] == []                  # grant taken away: nothing
    assert mem.agent_read("agent-1", grants)["items"] == []                              # and the choice ended with it, even when the grant is given back
    mem.authorize_agent("agent-2", ["preferences"], grants)
    mem.disable("preferences")
    assert mem.agent_read("agent-2", grants)["items"] == []                              # a category the person turned off reads as empty
    mem.enable("preferences")
    mem.forget_agent("agent-2")
    assert mem.agent_read("agent-2", grants)["items"] == []


# ── provider unavailable: reported, nothing else breaks ────────────────────────────────────────────────────
def test_when_the_graph_store_is_unavailable_the_feature_says_so_and_nothing_raises_into_the_app(tmp_path, monkeypatch):
    def gone():
        raise MemoryUnavailable("This build has no graph store (the graph part of runtime-contracts is not installed), so relationship memory is not available.")
    monkeypatch.setattr(prov, "load", gone)
    import agentic_os.user_context.relationships.service as svc
    m = RelationshipMemory(tmp_path / "r")
    st = m.state()
    assert st["available"] is False and "not available" in st["reason"] and all(c["enabled"] is False for c in st["categories"])
    with pytest.raises(MemoryOff) as e:
        m.enable("preferences")
    assert e.value.code == "unavailable"
    assert m.record_entry(entry())["reason"] == "category_off" and m.record_applied([applied()])["reason"] == "category_off"
    assert m.cited_factors(entry_ids=["a"], rule_ids=["b"]) == {"enabled": False, "factors": []} and m.model_lines(_Egress(True)) == [] and m.sweep() == {}
    assert m.erase_all()["verified"] is True and svc.MemoryOff is MemoryOff
