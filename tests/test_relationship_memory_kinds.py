"""Four kinds of memory with separate authority and retention; provider terms; learned observations never promoted by themselves; deletion across every place a copy lives.

Binding requirements of the owner (items 6, 8, 9, 10, 12). Provider terms use ProviderPolicy-shaped objects (``tests/_relmem_helpers.provider_policy``); a test also runs against the
real ``runtime_contracts.integration`` classes when ``RUNTIME_CONTRACTS_I1`` names a checkout of PR #49 (skipped otherwise).
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from agentic_os.user_context.model import ContextError, validate_entry
from agentic_os.user_context.relationships import CATEGORIES, CATEGORY_KIND, KINDS, RelationshipMemory
from tests._relmem_helpers import Clock, applied, entry, needs_graph, provider_policy, real_provider_policy

pytestmark = needs_graph
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def clock():
    return Clock()


def make(tmp_path, clock, **kw):
    return RelationshipMemory(tmp_path / "relationships", clock=clock, **kw)


def items(mem, cat, **kw):
    return mem.list_edges(cat, **kw)["items"]


def all_bytes(mem):
    return b"".join(f.read_bytes() for f in sorted(mem.dir.rglob("*")) if f.is_file())


# ── 6. four kinds, separate authority and retention ────────────────────────────────────────────────────────
def test_there_are_four_kinds_each_with_its_own_authority_default_retention_and_categories():
    assert set(KINDS) == {"user_declared", "evidence_backed", "episodic", "learned"}
    assert {k: v["authority"] for k, v in KINDS.items()} == {"user_declared": "authoritative", "evidence_backed": "evidence-bound", "episodic": "record-of-events", "learned": "hint"}
    assert {k: v["retention_days"] for k, v in KINDS.items()} == {"user_declared": 365, "evidence_backed": 90, "episodic": 90, "learned": 30}
    assert sorted(c for v in KINDS.values() for c in v["categories"]) == sorted(CATEGORIES) and len(CATEGORY_KIND) == len(CATEGORIES)
    assert all(v["authority_words"] and v["deletion_words"] for v in KINDS.values())


def test_the_kind_is_in_storage_state_items_model_lines_and_agent_answers(tmp_path, clock):
    class Egress:
        def decide(self, cats): return type("D", (), {"permitted": True})()
    mem = make(tmp_path, clock, evidence_authorized=lambda s: True)
    for c in CATEGORIES:
        mem.enable(c)
    mem.record_entry(entry())
    mem.record_applied([applied()])
    mem.record_learning(learned="timing note", reason="seen on applied steps", evidence_ref="followup:crm/rec_fu_1", extractor_id="r", extractor_version="1", subject="rule/won-deal")
    st = mem.state()
    assert {c["category"]: (c["kind"], c["authority"]) for c in st["categories"]} == {"preferences": ("user_declared", "authoritative"), "decisions": ("user_declared", "authoritative"),
                                                                                   "evidence_relationships": ("evidence_backed", "evidence-bound"), "workflow_history": ("episodic", "record-of-events"),
                                                                                   "runtime_learning": ("learned", "hint")}
    assert st["kinds"]["learned"]["max_retention_days"] == 365 and st["kinds"]["learned"]["default_retention_days"] == 30
    assert len({p.name for p in mem.graphs_dir.iterdir() if p.name.endswith(".graph.sqlite")}) == 5                     # a store each: kinds never share a file
    assert {i["kind"] for i in items(mem, "preferences")} == {"user_declared"} and {i["authority"] for i in items(mem, "runtime_learning")} == {"hint"}
    text = "\n".join(mem.model_lines(Egress()))
    assert "[memory:user_declared:preferences; authority: authoritative]" in text and "[memory:episodic:workflow_history; authority: record-of-events]" in text
    assert "[memory:learned:runtime_learning; authority: hint]" in text and "must not be treated as the person's rules, permissions or facts" in text
    mem.authorize_agent("a1", ["runtime_learning", "preferences"], ("memory.read",))
    got = mem.agent_read("a1", ("memory.read",))
    assert {c["category"]: c["items"][0]["authority"] for c in got["items"]} == {"preferences": "authoritative", "runtime_learning": "hint"}


def test_retention_defaults_and_ceilings_differ_by_kind(tmp_path, clock):
    mem = make(tmp_path, clock)
    for c in CATEGORIES:
        mem.enable(c)
    assert {c["category"]: c["retention_days"] for c in mem.state()["categories"]} == {"preferences": 365, "decisions": 365, "evidence_relationships": 90, "workflow_history": 90, "runtime_learning": 30}
    assert mem.set_retention("preferences", 3650)["retention_days"] == 3650
    with pytest.raises(ContextError) as e:
        mem.set_retention("runtime_learning", 366)                                                 # a hint may not be kept for years
    assert e.value.code == "bad_retention"


def test_a_learned_note_is_deleted_with_the_evidence_it_cites_and_never_outlives_it(tmp_path, clock):
    mem = make(tmp_path, clock)
    mem.enable("workflow_history")
    mem.enable("runtime_learning")
    mem.record_applied([applied(), applied(rid="rec_fu_2", step="s2", proposal="fp_2")])
    ev = dict(reason="seen on the applied step", extractor_id="r", extractor_version="1", subject="rule/won-deal")
    mem.record_learning(learned="note about step one", evidence_ref="followup:crm/rec_fu_1", **ev)
    mem.record_learning(learned="note about step two", evidence_ref="followup:crm/rec_fu_2", **ev)
    mem.record_learning(learned="note about nothing in memory", evidence_ref="a document we did not record", **ev)
    out = mem.delete("workflow_history", source_id="followup:crm/rec_fu_1")
    assert out["verified"] and {i["src_label"][:19] for i in items(mem, "runtime_learning") if i["relation_type"] == "x-agentic-os.learned_from"} == {"note about step two", "note about nothing "}
    assert b"note about step one" not in all_bytes(mem)
    clock.advance(days=100)                                                                         # the evidence lapses (90 days); so does the note (30)
    assert mem.sweep()
    assert items(mem, "runtime_learning") == [] and items(mem, "workflow_history") == []
    mem.record_applied([applied(rid="rec_fu_9", step="s9", proposal="fp_9")])
    mem.record_learning(learned="note nine", evidence_ref="followup:crm/rec_fu_9", **ev)
    mem.delete("workflow_history", everything=True)
    assert items(mem, "runtime_learning") == []                                                     # emptying the evidence's category takes its derived notes
    mem.record_applied([applied(rid="rec_fu_9", step="s9", proposal="fp_9")])
    mem.record_learning(learned="note ten", evidence_ref="followup:crm/rec_fu_9", **ev)
    mem.disable("workflow_history")
    assert items(mem, "runtime_learning") == [] and b"rec_fu_9" not in all_bytes(mem) and b"note nine" not in all_bytes(mem) and b"note ten" not in all_bytes(mem)


# ── evidence-backed relationships: only from what is authorized now ────────────────────────────────────────
EV = dict(relation_type="core.exception_to", src="contract#7.2", dst="contract#7.1", source_id="src-abc", source_version="v3", content_hash="rcv1:" + "a" * 64,
          locator="page 4, lines 10-14", quote="Section 7.2 is an exception to section 7.1.", extractor_id="aos.term-reader", extractor_version="1", provider="local")


def test_an_evidence_backed_relationship_needs_an_authorized_source_a_citation_and_a_document_relation(tmp_path, clock):
    live = {"src-abc"}
    mem = make(tmp_path, clock, evidence_authorized=lambda s: s in live)
    with pytest.raises(ContextError) as e:
        mem.record_evidence_relationship(**EV)
    assert e.value.code == "category_off"
    mem.enable("evidence_relationships")
    out = mem.record_evidence_relationship(**EV)
    assert out["recorded"] and out["authority"] == "evidence-bound" and out["source_id"] == "evidence:local/src-abc" and out["complete_extraction"] is False
    row = items(mem, "evidence_relationships")[0]
    assert row["kind"] == "evidence_backed" and row["relation_type"] == "core.exception_to"
    assert row["provenance"]["source_version"] == "v3" and row["provenance"]["locator"] == "page 4, lines 10-14" and row["provenance"]["quote_hash"].startswith("rcv1:")
    assert row["provenance"]["content_hash"] == "rcv1:" + "a" * 64 and b"Section 7.2 is an exception" not in all_bytes(mem)           # the quote is a digest, not stored text
    live.clear()                                                                                    # the registration ended
    for kw, code in (({}, "not_authorized"), ({"source_id": "src-abc", "relation_type": "core.prefers"}, "bad_relation"), ({"quote": ""}, "quote_required"),
                     ({"content_hash": "nope"}, "bad_evidence")):
        live.add("src-abc") if code != "not_authorized" else None
        with pytest.raises(ContextError) as e:
            mem.record_evidence_relationship(**{**EV, **kw})
        assert e.value.code == code, (kw, e.value.code)
    assert len(items(mem, "evidence_relationships")) == 1                                           # every refusal wrote nothing
    assert make(tmp_path / "x", clock).state()["categories"][2]["enabled"] is False
    nochecker = make(tmp_path / "y", clock)
    nochecker.enable("evidence_relationships")
    with pytest.raises(ContextError) as e:
        nochecker.record_evidence_relationship(**EV)
    assert e.value.code == "not_authorized"                                                         # no way to check authorization means no recording


def test_evidence_relationships_are_removed_by_their_source_document(tmp_path, clock):
    mem = make(tmp_path, clock, evidence_authorized=lambda s: True)
    mem.enable("evidence_relationships")
    mem.record_evidence_relationship(**EV, src_label="clause seven point two")
    out = mem.delete("evidence_relationships", source_id="evidence:local/src-abc")
    assert out["edges_removed"] == 1 and out["verified"] and b"clause seven point two" not in all_bytes(mem) and b"src-abc" not in all_bytes(mem).replace(b"scope-", b"")


# ── 8. a learned observation is never silently anything else ───────────────────────────────────────────────
@pytest.fixture
def learned(tmp_path, clock):
    mem = make(tmp_path, clock)
    mem.enable("runtime_learning")
    mem.record_learning(learned="owners are usually Sam", reason="seen on three applied steps", evidence_ref="followup:crm/rec_fu_1", extractor_id="r", extractor_version="1", subject="rule/won-deal")
    eid = next(i["id"] for i in items(mem, "runtime_learning") if i["relation_type"] == "x-agentic-os.learned_from")
    return mem, eid


class _Store:
    def __init__(self): self.added = []
    def add(self, data, *, actor, source):
        self.added.append((data, actor, source))
        return entry("uc_new", kind=data["kind"], key=data["key"], value=data["value"], source=source)


def test_promotion_to_a_grant_or_a_fact_is_always_refused_even_when_confirmed(learned):
    mem, eid = learned
    store = _Store()
    for to in ("grant", "fact"):
        with pytest.raises(ContextError) as e:
            mem.promote_observation(eid, to=to, person="local-owner", confirm=True, reason="I want this to be a rule now", entry={"kind": "rule", "key": "a.b", "value": 1}, store=store)
        assert e.value.code == "promotion_refused", to
    assert store.added == []
    audit = [json.loads(l) for l in mem.audit_path.read_text().splitlines()]
    assert [a["event"] for a in audit if a["event"].startswith("promotion")] == ["promotion_refused", "promotion_refused"]


def test_promotion_to_a_constraint_needs_the_person_a_confirmation_a_reason_and_an_entry_they_wrote(learned):
    mem, eid = learned
    store = _Store()
    good = dict(to="constraint", person="local-owner", confirm=True, reason="I looked at it and agree", entry={"kind": "rule", "key": "followup.skip_below", "value": 100}, store=store)
    for patch, code in (({"confirm": None}, "promotion_refused"), ({"confirm": "yes"}, "promotion_refused"), ({"person": ""}, "promotion_refused"), ({"reason": "ok"}, "reason_required"),
                        ({"entry": None}, "bad_request"), ({"entry": {"kind": "preference", "key": "a.b", "value": 1}}, "bad_request"),
                        ({"entry": {"kind": "rule", "key": "a.b", "value": 1, "source": "agent"}}, "bad_request"), ({"to": "approve"}, "bad_request")):
        with pytest.raises(ContextError) as e:
            mem.promote_observation(eid, **{**good, **patch})
        assert e.value.code == code, (patch, e.value.code)
    with pytest.raises(ContextError) as e:
        mem.promote_observation("rcv1:" + "0" * 64, **good)
    assert e.value.code == "not_found" and store.added == []                                         # nothing was written by any refusal
    made = []
    out = mem.promote_observation(eid, **good, on_entry=made.append)
    assert out["promoted"] and out["by"] == "local-owner" and out["at"].startswith("2026-11-30") and out["observation_authority"] == "hint"
    data, actor, source = store.added[0]
    assert (actor, source) == ("local-owner", "user") and data == {"kind": "rule", "key": "followup.skip_below", "value": 100}          # the person's own words, nothing copied from the note
    assert [e.id for e in made] == ["uc_new"]
    ev = [json.loads(l) for l in mem.audit_path.read_text().splitlines() if '"promote"' in l]
    assert ev and ev[0]["actor"] == "local-owner" and ev[0]["to"] == "constraint" and ev[0]["entry"] == "uc_new" and ev[0]["ts"]
    assert items(mem, "runtime_learning")[0]["authority"] == "hint"                                    # the observation is unchanged: still a labelled hint


def test_only_the_promotion_module_can_write_context_and_nothing_in_memory_touches_grants_or_resolution():
    pkg = ROOT / "agentic_os" / "user_context" / "relationships"
    for p in sorted(pkg.glob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not any(m and (m.startswith("agentic_os.local_agents") or "authority" in m or "permissions" in m or m.startswith("agentic_os.agent_gateway") or m.endswith("user_context.resolve")
                                or m.endswith("user_context.store")) for m in modules), (p.name, modules)
        calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert not calls & {"add_many", "set_enabled", "set_agent_sources", "issue_authority", "connect_agent", "authorize_sources"}, (p.name, calls)
        stores = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id == "store"]
        assert (p.name == "promotion.py") or not stores, p.name                                       # only the promotion module writes into the person's context
    assert "store.add" in (pkg / "promotion.py").read_text()
    assert "relationships" not in (ROOT / "agentic_os" / "user_context" / "resolve.py").read_text() and "relationships" not in (ROOT / "agentic_os" / "sidekick" / "followup.py").read_text()


def test_context_cannot_come_from_a_learned_observation_and_memory_never_changes_a_proposal_digest(learned):
    mem, _ = learned
    for src in ("learned", "runtime", "model", "memory"):
        with pytest.raises(ContextError):
            validate_entry({"kind": "rule", "key": "followup.skip_below", "value": 1}, source=src)
    from agentic_os.sidekick import followup
    import inspect
    assert "memory" not in inspect.signature(followup.propose).parameters and "memory" not in inspect.signature(followup.apply_steps).parameters


def test_a_learned_note_is_shown_only_as_a_labelled_cited_hint_apart_from_the_persons_own_choices(tmp_path, clock):
    mem = make(tmp_path, clock)
    for c in ("preferences", "workflow_history", "runtime_learning"):
        mem.enable(c)
    mem.record_entry(entry("uc_owner", value="Sam"))
    mem.record_applied([applied()])
    mem.record_learning(learned="invoices follow within a week", reason="seen on four applied steps", evidence_ref="followup:crm/rec_fu_1", extractor_kind="model", extractor_id="m1", extractor_version="2",
                        subject="rule/won-deal")
    out = mem.cited_factors(entry_ids=["uc_owner"], rule_ids=["won-deal"])
    assert {f["kind"] for f in out["factors"]} == {"preference", "workflow_history"} and not any("invoices follow" in json.dumps(f) for f in out["factors"])
    [hint] = out["hints"]
    assert hint["kind"] == "learned_hint" and hint["authority"] == "hint" and hint["text"].startswith("Hint, not your rule: invoices follow within a week")
    assert "not verified" in hint["label"] and hint["provenance"]["extractor"] == {"kind": "model", "id": "m1", "version": "2"} and hint["provenance"]["locator"] == "followup:crm/rec_fu_1"
    assert hint["complete"] is False and "never act as your rules" in out["hints_note"]               # a model-made note is never complete evidence
    off = make(tmp_path / "other", clock)
    off.enable("preferences")
    assert off.cited_factors(entry_ids=[], rule_ids=["won-deal"])["hints"] == []


# ── 9. provider terms: data-use classes, retention limits, learning and embeddings ─────────────────────────
def _policies(**kw):
    table = {"whatsapp": provider_policy("whatsapp", restricted=True, execution_traces=dict(retention_days=7), runtime_learning=dict(), embeddings=dict()),
             "crm": provider_policy("crm", derived_relationships=dict(retention_days=30), runtime_learning=dict(learning_allowed=True, learning_basis="decision-17"),
                                    embeddings=dict(learning_allowed=True, learning_basis="decision-17")),
             "nodata": provider_policy("nodata", execution_traces=dict(retention_days=0), runtime_learning=dict(retention_days=0))}
    return table.get


def test_restricted_provider_data_is_excluded_from_learning_and_embeddings_by_default_and_tagged(tmp_path, clock):
    mem = make(tmp_path, clock, policies=_policies(), app_provider=lambda app: {"chat": ("whatsapp", "bind-1")}.get(app, (app, "")))
    mem.enable("workflow_history")
    mem.record_applied([applied(app="chat", rid="rec_chat_1", step="s1"), applied(app="crm", rid="rec_crm_1", step="s2", proposal="fp_2")])
    by = {i["data_use"]["provider"]: i for i in items(mem, "workflow_history") if i["relation_type"] == "x-agentic-os.followed_up"}
    assert set(by) == {"whatsapp", "crm"} and by["whatsapp"]["data_use"]["binding"] == "bind-1" and by["whatsapp"]["provenance"]["source_id"] == "followup:whatsapp#bind-1/rec_chat_1"
    assert by["whatsapp"]["data_use"]["restricted_provider"] is True and by["crm"]["data_use"]["restricted_provider"] is False
    assert all(not v["data_use"]["learning_eligible"] and not v["data_use"]["embedding_eligible"] for v in by.values())          # nothing allowed by default
    assert mem.learning_view("workflow_history") == [] and mem.embedding_candidates("workflow_history") == []
    mem.set_data_use("workflow_history", learning="allowed")
    assert mem.learning_view("workflow_history") == [] or {v["data_use"]["provider"] for v in mem.learning_view("workflow_history")} == set()   # execution_traces: no policy allows learning
    mem.enable("runtime_learning")
    mem.record_learning(learned="chat note", reason="read from a chat the person had", evidence_ref="chat:1", extractor_id="r", extractor_version="1", provider="whatsapp", binding="bind-1")
    mem.record_learning(learned="crm note", reason="read from a crm record the person had", evidence_ref="crm:1", extractor_id="r", extractor_version="1", provider="crm")
    mem.set_data_use("runtime_learning", learning="allowed")
    got = {v["data_use"]["provider"] for v in mem.learning_view("runtime_learning")}
    assert got == {"crm"}                                                                              # whatsapp: restricted, and its policy does not allow learning
    mem.set_data_use("runtime_learning", restricted_sources="allowed")
    assert {v["data_use"]["provider"] for v in mem.learning_view("runtime_learning")} == {"crm"}       # the person allowing it is not enough when the provider's own terms say no
    assert {v["data_use"]["provider"] for v in mem.embedding_candidates("runtime_learning")} == {"crm"}
    assert mem.use_allowed("runtime_learning", "whatsapp", "embedding") is False


def test_a_provider_retention_limit_shorter_than_the_categorys_applies_to_its_items_only(tmp_path, clock):
    mem = make(tmp_path, clock, policies=_policies(), app_provider=lambda app: {"chat": ("whatsapp", "bind-1")}.get(app, (app, "")))
    mem.enable("workflow_history", retention_days=90)
    mem.record_applied([applied(app="chat", rid="rec_chat_1", step="s1"), applied(app="crm", rid="rec_crm_1", step="s2", proposal="fp_2")])
    chat = next(i for i in items(mem, "workflow_history") if "rec_chat_1" in i["src"])
    assert chat["data_use"]["provider_retention_days"] == 7 and chat["expires_at"][:10] == "2026-12-07"            # the shorter of the two is what is shown
    clock.advance(days=8)
    left = {i["data_use"]["provider"] for i in items(mem, "workflow_history")}
    assert left == {"crm"}                                                                              # gone before anything reads it, from the files too
    assert b"rec_chat_1" not in all_bytes(mem) and b"rec_crm_1" in all_bytes(mem)


def test_a_provider_that_forbids_retention_gets_nothing_recorded(tmp_path, clock):
    mem = make(tmp_path, clock, policies=_policies(), app_provider=lambda app: (app, ""))
    mem.enable("workflow_history")
    out = mem.record_applied([applied(app="nodata", rid="rec_nd_1")])
    assert out == {"recorded": False, "reason": "provider_forbids_retention", "category": "workflow_history"} and items(mem, "workflow_history") == []
    mem.enable("runtime_learning")
    with pytest.raises(ContextError) as e:
        mem.record_learning(learned="a note", reason="from restricted material", evidence_ref="x:1", extractor_id="r", extractor_version="1", provider="nodata")
    assert e.value.code == "provider_forbids_retention" and items(mem, "runtime_learning") == []


def test_the_real_provider_policy_contract_drives_the_same_decisions(tmp_path, clock):
    I = real_provider_policy()
    if I is None:
        pytest.skip("set RUNTIME_CONTRACTS_I1 to a checkout of runtime-contracts PR #49 to run this against the real ProviderPolicy")
    du = lambda c, **k: I.DataUsePolicy(I.DataClass(c), **k)
    rest = I.ProviderPolicy("whatsapp", "v1", ("send",), restricted=True,
                            data_use=tuple(du(c.value, **({"retention_days": 7} if c.value == "execution_traces" else {})) for c in I.DataClass))
    ok = I.ProviderPolicy("crm", "v1", ("read",), data_use=tuple(du(c.value, **({"learning_allowed": True, "learning_basis": "decision-17"} if c.value == "runtime_learning" else {})) for c in I.DataClass))
    mem = make(tmp_path, clock, policies=[rest, ok], app_provider=lambda app: {"chat": ("whatsapp", "b1")}.get(app, (app, "")))
    mem.enable("workflow_history")
    mem.enable("runtime_learning")
    mem.record_applied([applied(app="chat", rid="rec_chat_1")])
    assert mem.provider_restricted("whatsapp") is True and mem.provider_limit_days("workflow_history", "whatsapp") == 7
    mem.set_data_use("runtime_learning", learning="allowed", restricted_sources="allowed")
    assert mem.use_allowed("runtime_learning", "crm", "learning") is True and mem.use_allowed("runtime_learning", "whatsapp", "learning") is False
    clock.advance(days=8)
    assert items(mem, "workflow_history") == []


# ── 10. deletion and expiry across every place a copy lives ────────────────────────────────────────────────
def test_every_copy_is_scanned_primary_wal_settings_audit_and_there_is_no_cache_index_or_duckdb_file(tmp_path, clock):
    mem = make(tmp_path, clock)
    mem.enable("preferences")
    mem.enable("workflow_history")
    mem.record_entry(entry(value="Zebra Crossing Ltd"))
    mem.record_applied([applied(rid="rec_fu_zed")])
    names = {f.name for f in mem.dir.rglob("*") if f.is_file()}
    assert {n.rsplit(".", 1)[-1] for n in names} <= {"sqlite", "json", "jsonl", "lock", "sqlite-wal", "sqlite-shm"} and not any("duck" in n for n in names)
    assert "duckdb" not in sys.modules or "agentic_os.user_context.relationships" not in str(sys.modules.get("duckdb"))
    pack = mem.export_pack("preferences")
    assert {f.name for f in mem.dir.rglob("*") if f.is_file()} == names                                  # exporting writes no file of its own: a saved export is the person's, outside this folder
    assert b"Zebra Crossing" in all_bytes(mem) and b"Zebra Crossing" in json.dumps(pack).encode()
    mem.delete("preferences", everything=True)
    mem.delete("workflow_history", source_id="followup:crm/rec_fu_zed")
    scanned = mem.scan_directory(["Zebra Crossing Ltd", "rec_fu_zed", "fp_1#s1"])
    assert scanned == [] and b"Zebra Crossing" not in all_bytes(mem)
    assert b"Zebra" not in mem.audit_path.read_bytes() and b"Zebra" not in mem.config_path.read_bytes()      # the audit and the settings never held content


def test_expiry_removes_from_the_wal_too_and_a_planted_remnant_in_any_file_is_found(tmp_path, clock):
    mem = make(tmp_path, clock)
    mem.enable("preferences", retention_days=5)
    mem.record_entry(entry(value="Quokka Holdings"))
    p, scope = mem._ready("preferences")
    assert b"Quokka Holdings" in all_bytes(mem)
    clock.advance(days=6)
    assert mem.sweep() == {"preferences": 2}
    assert b"Quokka Holdings" not in all_bytes(mem) and mem.scan_directory(["Quokka Holdings"]) == []
    (mem.dir / "relationship-memory.json.bak").write_bytes(b"a stray copy of Quokka Holdings")        # something a backup step might have left
    assert mem.scan_directory(["Quokka Holdings"]) == ["relationship-memory.json.bak"]


def test_remove_everything_leaves_nothing_but_the_audit_and_says_what_it_cannot_reach(tmp_path, clock):
    mem = make(tmp_path, clock)
    for c in CATEGORIES:
        mem.enable(c)
    mem.record_entry(entry(value="Walrus Partners"))
    out = mem.erase_all()
    assert out["verified"] and out["remnants"] == [] and b"Walrus" not in all_bytes(mem)
    assert {f.name for f in mem.dir.rglob("*") if f.is_file()} <= {"relationship-memory.json", "relationship-memory.json.lock", "relationship-memory-audit.jsonl"}
    assert "snapshots or backups" in mem.state()["storage_note"] and "secure wipe" in " ".join(mem.state()["not_guaranteed"])


# ── 12. business identity: referenced by id only; workflows never depend on memory ─────────────────────────
def test_an_applied_record_may_reference_a_business_identity_by_opaque_id_and_nothing_more(tmp_path, clock):
    mem = make(tmp_path, clock)
    mem.enable("workflow_history")
    mem.record_applied([{**applied(), "identity_refs": ["bid_7f3a", "not valid!", "bid_9c"]}])
    rows = items(mem, "workflow_history")
    assert {r["dst"] for r in rows if r["relation_type"] == "x-agentic-os.concerns"} == {"identity/bid_7f3a", "identity/bid_9c"}
    assert all(r["dst_label"] == f"business identity {r['dst'][9:]}" for r in rows if r["relation_type"] == "x-agentic-os.concerns")
    res = mem.query(category="workflow_history", seeds=["identity/bid_7f3a"], direction="in", relation_types=["x-agentic-os.concerns", "x-agentic-os.followed_up"], max_depth=2)["results"]["workflow_history"]
    assert {h["node_ref"] for h in res["hits"]} >= {"record/crm/tasks/rec_fu_1", "rule/won-deal"}
    src = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "agentic_os" / "user_context" / "relationships").glob("*.py"))
    assert "identity_resolution" not in src and "resolve_identity" not in src and "business_identity" in src


def test_a_business_workflow_never_depends_on_memory_even_when_every_part_of_it_fails(tmp_path, monkeypatch):
    from tests._desktop_world import DesktopWorld
    from tests.test_user_context_followup import DEALS, INVOICES, ONBOARDING, add_deal, define_workflow, entry as ctx_entry, propose
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    for d in (DEALS, ONBOARDING, INVOICES):
        w.install_app(d)
    w.post("/api/memory/relations/categories/workflow_history/enabled", {"enabled": True})
    w.post("/api/memory/relations/categories/preferences/enabled", {"enabled": True})
    mem = w.app.state.relationship_memory

    def boom(*a, **k):
        raise RuntimeError("the graph store exploded")
    for name in ("record_applied", "record_entry", "cited_factors", "model_lines", "erase_all"):
        monkeypatch.setattr(mem, name, boom)
    r = w.post("/api/context/entries", {"kind": "preference", "key": "followup.owner", "value": "Sam"})
    assert r.status_code == 200
    add_deal(w, "Acme", 12000)
    define_workflow(w)
    p = propose(w)["proposals"][0]
    applied_ = w.post("/api/workflows/followup/apply", {"proposal_id": p["proposal_id"], "digest": p["digest"], "approve": ["s1"]})
    assert applied_.status_code == 200 and applied_.json()["results"][0]["result"] == "applied"        # the business step was applied
    out = w.post("/api/context/remove-all", {"confirm": "remove all my context"})
    assert out.status_code == 200 and out.json()["removed"] >= 2 and out.json()["memory"]["verified"] is False


# ── consent and provider terms propagate; success confers no authority ─────────────────────────────────────
def _consent(granted):
    return lambda tenant, subject, channel, purpose: (subject, channel, purpose) in granted


def test_revoking_consent_removes_what_was_derived_from_that_interaction_in_every_category(tmp_path, clock):
    granted = {("ada@example.test", "email", "followup"), ("ada@example.test", "whatsapp", "followup"), ("bob@example.test", "email", "followup")}
    mem = make(tmp_path, clock, consent_check=_consent(granted), evidence_authorized=lambda s: True)
    for c in ("workflow_history", "runtime_learning", "evidence_relationships", "preferences"):
        mem.enable(c)
    ada_mail = {"subject": "ada@example.test", "channel": "email", "purpose": "followup"}
    ada_chat = {"subject": "ada@example.test", "channel": "whatsapp", "purpose": "followup"}
    bob = {"subject": "bob@example.test", "channel": "email", "purpose": "followup"}
    mem.record_applied([{**applied(rid="rec_ada_mail", step="s1"), "interaction": ada_mail}, {**applied(rid="rec_ada_chat", step="s2", proposal="fp_2"), "interaction": ada_chat},
                        {**applied(rid="rec_bob", step="s3", proposal="fp_3"), "interaction": bob}, applied(rid="rec_none", step="s4", proposal="fp_4")])
    mem.record_learning(learned="ada answers on mondays", reason="seen on two applied steps", evidence_ref="followup:crm/rec_ada_mail", extractor_id="r", extractor_version="1", interaction=ada_mail)
    mem.record_evidence_relationship(**{**EV, "interaction": ada_mail})
    mem.record_entry(entry(value="Sam"))
    row = next(i for i in items(mem, "workflow_history") if "rec_ada_mail" in i["src"])
    assert row["interaction"]["channel"] == "email" and "ada@example.test" not in json.dumps(row) and b"ada@example.test" not in all_bytes(mem)    # the subject is held as a digest only
    out = mem.consent_revoked("local", "ada@example.test", "email", "followup", source="consent record rcv1:abc")
    assert out["verified"] and out["remnants"] == [] and out["edges_removed"].keys() >= {"workflow_history", "runtime_learning", "evidence_relationships"}
    left = {i["src"] for i in items(mem, "workflow_history") if i["relation_type"] == "x-agentic-os.followed_up" or True}
    text = json.dumps(items(mem, "workflow_history"))
    assert "rec_ada_mail" not in text and "rec_ada_chat" in text and "rec_bob" in text and "rec_none" in text           # other channels, other subjects and non-interaction items stay
    assert items(mem, "runtime_learning") == [] and items(mem, "evidence_relationships") == [] and len(items(mem, "preferences")) == 2
    assert b"rec_ada_mail" not in all_bytes(mem) and b"ada answers on mondays" not in all_bytes(mem)
    mem.consent_revoked("local", "ada@example.test")                                                                      # every channel and purpose (a suppression)
    assert "rec_ada_chat" not in json.dumps(items(mem, "workflow_history")) and "rec_bob" in json.dumps(items(mem, "workflow_history"))
    audit = mem.audit_path.read_text()
    assert "consent_revoked" in audit and "ada@example.test" not in audit and "rcv1:abc" in audit


def test_nothing_is_derived_from_an_interaction_whose_consent_does_not_stand(tmp_path, clock):
    mem = make(tmp_path, clock, consent_check=_consent({("ada@example.test", "email", "followup")}))
    mem.enable("workflow_history")
    mem.enable("runtime_learning")
    ok = {"subject": "ada@example.test", "channel": "email", "purpose": "followup"}
    no = {"subject": "ada@example.test", "channel": "email", "purpose": "marketing"}
    assert mem.record_applied([{**applied(), "interaction": no}]) == {"recorded": False, "reason": "consent_not_granted", "category": "workflow_history"}
    with pytest.raises(ContextError) as e:
        mem.record_learning(learned="a note", reason="derived from an interaction", evidence_ref="x:1", extractor_id="r", extractor_version="1", interaction=no)
    assert e.value.code == "consent_not_granted"
    with pytest.raises(ContextError) as e:
        mem.record_learning(learned="a note", reason="derived from an interaction", evidence_ref="x:1", extractor_id="r", extractor_version="1", interaction={"subject": "", "channel": "email", "purpose": "x"})
    assert e.value.code == "bad_interaction"
    assert items(mem, "workflow_history") == [] and items(mem, "runtime_learning") == []
    assert mem.record_applied([{**applied(), "interaction": ok}])["recorded"]


def test_a_provider_whose_terms_restrict_use_is_kept_out_of_learning_and_embeddings_after_a_consent_revocation_too(tmp_path, clock):
    mem = make(tmp_path, clock, policies=_policies(), app_provider=lambda app: {"chat": ("whatsapp", "bind-1")}.get(app, (app, "")))
    mem.enable("workflow_history")
    mem.record_applied([{**applied(app="chat", rid="rec_chat_1"), "interaction": {"subject": "ada@example.test", "channel": "whatsapp", "purpose": "followup"}}])
    mem.set_data_use("workflow_history", learning="allowed", restricted_sources="allowed")
    assert mem.learning_view("workflow_history") == [] and mem.embedding_candidates("workflow_history") == []
    mem.consent_revoked("local", "ada@example.test", "whatsapp", "followup")
    assert items(mem, "workflow_history") == []


def test_what_worked_before_confers_no_authority_and_no_enforcement_or_approval_module_reads_memory():
    """Historical success (an applied or answered follow-up) is a labelled hint at most. It is never read by the standing authorizer, consent checks, provider-policy enforcement, any
    approval path or the permissions plane; nothing outside the mounting modules imports the memory package."""
    importers = []
    for p in sorted((ROOT / "agentic_os").rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith("agentic_os/user_context/relationships/"):
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            mods = [n.module or ""] if isinstance(n, ast.ImportFrom) else [a.name for a in n.names] if isinstance(n, ast.Import) else []
            if any(m.startswith("agentic_os.user_context.relationships") or m == "relationships" or (isinstance(n, ast.ImportFrom) and n.level and (n.module or "").startswith("relationships")) for m in mods):
                importers.append(rel)
            if isinstance(n, ast.ImportFrom) and n.level and "relationships" in (n.module or "") + " ".join(a.name for a in n.names):
                importers.append(rel)
    assert sorted(set(importers)) == ["agentic_os/knowledge/session_graphs.py", "agentic_os/projects/context_api.py", "agentic_os/projects/memory_api.py"], sorted(set(importers))
    for d in ("integration", "governance", "mission", "agent_gateway"):
        for p in sorted((ROOT / "agentic_os" / d).rglob("*.py")):
            assert "user_context.relationships" not in p.read_text(encoding="utf-8"), p
    for name in ("permissions.py", "app_gate.py", "approvals.py", "local_capability.py"):
        f = ROOT / "agentic_os" / name
        assert not f.exists() or "relationships" not in f.read_text(encoding="utf-8"), name
    # and the memory package imports none of the enforcement modules (consent, standing authorization, provider policy): it is told, never consulted
    for p in sorted((ROOT / "agentic_os" / "user_context" / "relationships").glob("*.py")):
        src = p.read_text(encoding="utf-8")
        assert not any(w in src for w in ("agentic_os.integration", "standing_authorization", "consent_store", "from agentic_os.governance", "agentic_os.mission")), p.name


def test_every_view_says_it_confers_no_authority(tmp_path, clock):
    mem = make(tmp_path, clock)
    for c in ("workflow_history", "runtime_learning"):
        mem.enable(c)
    mem.record_applied([applied()])
    mem.record_learning(learned="this follow-up worked", reason="the customer answered", evidence_ref="followup:crm/rec_fu_1", extractor_id="r", extractor_version="1", subject="rule/won-deal")
    assert all(i["confers_authority"] is False for c in ("workflow_history", "runtime_learning") for i in items(mem, c))
    out = mem.cited_factors(entry_ids=[], rule_ids=["won-deal"])
    assert out["confers_authority"] is False and out["hints"] and out["hints"][0]["authority"] == "hint"
