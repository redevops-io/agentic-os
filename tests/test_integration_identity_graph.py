"""The persisted, tenant-scoped identity graph: contact-point keys, the ladder deciding attachment, nothing merged without a
person, lineage, persistence, tenant isolation, erasure with a remnants check."""
from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import threading

import pytest

from agentic_os.integration import identity_graph as ig
from agentic_os.integration.identity_graph import (
    BindingConflict, IdentityError, IdentityGraphPort, SqliteIdentityStore, open_identity_store)
from runtime_contracts.business import ContactPoint as CP
from runtime_contracts.business import Lead, Provenance, ResolutionState
from runtime_contracts.world import IdentityGraph

T, U = "acme", "globex"
E1, E2 = "pat@example.org", "pat.doe@work.example"
P1, P2 = "+14155550100", "+14155550199"


@pytest.fixture
def store(tmp_path):
    clock = [1_800_000_000.0]

    def tick():
        clock[0] += 1
        return clock[0]
    s = open_identity_store(str(tmp_path / "ids" / "identity.db"), clock=tick)
    yield s
    s.close()


def _ent(store, tenant, *points, **kw):
    r = store.observe(tenant, points=[CP.from_key(p) if isinstance(p, str) else p for p in points], **kw)
    assert r.state in ("created", "matched", "attached"), r
    return r.entity_id


def test_the_store_satisfies_the_port(store):
    assert isinstance(store, IdentityGraphPort)


def test_file_and_directory_are_private(store):
    mode = lambda p: os.stat(p).st_mode & 0o777  # noqa: E731
    assert mode(os.path.dirname(store.path)) == 0o700 and mode(store.path) == 0o600


# ── keys ──
def test_a_new_point_makes_an_entity_and_the_same_point_finds_it_however_it_is_written(store):
    r = store.observe(T, points=[CP.email("Pat@Example.ORG")], name="Pat Doe")
    assert r.state == "created"
    assert store.find(T, CP.email(" pat@example.org ")) == r.entity_id
    assert store.find(T, "email:pat@example.org") == r.entity_id
    assert store.find(T, CP.phone(P1)) is None
    assert store.observe(T, points=[CP.email("PAT@example.org")]).state == "matched"
    assert len(store.entities(T)) == 1


def test_phone_and_handle_keys(store):
    a = _ent(store, T, CP.phone("+1 (415) 555-0100"))
    b = _ent(store, T, CP.handle("instagram", "@Pat_Doe"))
    assert a != b
    assert store.find(T, CP.phone("0014155550100")) == a
    assert store.find(T, CP.handle("instagram", "pat_doe")) == b
    assert store.find(T, CP.handle("telegram", "pat_doe")) is None          # a handle belongs to its channel


def test_an_observation_with_nothing_to_key_on_does_nothing(store):
    assert store.observe(T).state == "no_keys"
    assert store.entities(T) == []


# ── the ladder decides attachment ──
def test_an_exact_email_resolves_and_the_new_phone_is_attached(store):
    eid = _ent(store, T, CP.email(E1))
    r = store.observe(T, points=[CP.email(E1), CP.phone(P1)])
    assert (r.state, r.entity_id, r.ladder) == ("attached", eid, "RESOLVED")
    assert store.find(T, CP.phone(P1)) == eid
    rec = store.get(T, eid)
    assert [p.key for p in rec.contact_points] == [f"email:{E1}", f"phone:{P1}"] and rec.state is ResolutionState.RESOLVED


def test_a_phone_alone_is_only_probable_so_a_new_email_is_parked_not_attached(store):
    eid = _ent(store, T, CP.phone(P1))
    r = store.observe(T, points=[CP.phone(P1), CP.email(E1)])
    assert (r.state, r.ladder) == ("parked", "PROBABLE") and r.parked_item
    assert store.find(T, CP.email(E1)) is None                                # nothing attached
    [item] = store.parked(T)
    assert item.entity_ids == (eid,) and f"email:{E1}" in item.points


def test_probable_attaches_only_on_an_explicit_opt_in_and_is_marked_probable_until_a_person_confirms(store):
    eid = _ent(store, T, CP.phone(P1))
    r = store.observe(T, points=[CP.phone(P1), CP.email(E1)], allow_probable=True)
    assert (r.state, r.ladder) == ("attached", "PROBABLE")
    assert store.get(T, eid).state is ResolutionState.PROBABLE
    with pytest.raises(IdentityError):
        store.confirm(T, eid, actor="system")
    store.confirm(T, eid, actor="alice")
    assert store.get(T, eid).state is ResolutionState.RESOLVED
    assert [e.op for e in store.lineage(T, eid)] == ["create", "attach", "confirm"]


def test_an_external_binding_is_a_strong_key(store):
    eid = _ent(store, T, CP.email(E1), bindings=[("twenty", "person-7")])
    r = store.observe(T, points=[CP.phone(P1)], bindings=[("twenty", "person-7")])
    assert (r.state, r.entity_id, r.ladder) == ("attached", eid, "RESOLVED")
    assert store.find_binding(T, "twenty", "person-7") == eid


# ── never auto-merge, park ──
def _two_people(store):
    a = _ent(store, T, CP.email(E1), name="Pat")
    b = _ent(store, T, CP.phone(P1), name="Patricia")
    return a, b


def test_an_observation_linking_two_entities_is_parked_as_ambiguous_and_nothing_merges(store):
    a, b = _two_people(store)
    r = store.observe(T, points=[CP.email(E1), CP.phone(P1)])
    assert (r.state, r.ladder, r.entity_id) == ("parked", "AMBIGUOUS", None)
    assert store.find(T, CP.email(E1)) == a and store.find(T, CP.phone(P1)) == b
    assert sorted(store.entities(T)) == sorted([a, b])
    assert not [e for e in store.lineage(T) if e.op in ("merge", "attach")]
    [item] = store.parked(T)
    assert item.ladder == "AMBIGUOUS" and set(item.entity_ids) == {a, b}


def test_the_same_observation_does_not_park_twice(store):
    _two_people(store)
    first = store.observe(T, points=[CP.email(E1), CP.phone(P1)])
    again = store.observe(T, points=[CP.phone(P1), CP.email(E1)])
    assert first.parked_item == again.parked_item and len(store.parked(T)) == 1


def test_a_person_approves_a_merge_and_the_lineage_says_what_moved(store):
    a, b = _two_people(store)
    item = store.observe(T, points=[CP.email(E1), CP.phone(P1), CP.phone(P2)]).parked_item
    with pytest.raises(IdentityError):
        store.approve(T, item, actor="system")
    keep = store.approve(T, item, actor="alice", keep=a)
    assert keep == a
    assert store.find(T, CP.phone(P1)) == a and store.find(T, CP.phone(P2)) == a      # the new phone attached too
    assert store.get(T, b).entity_id == a                                              # the dropped id answers as the survivor
    assert store.parked(T) == [] and len(store.parked(T, "approved")) == 1
    merge = [e for e in store.lineage(T, b) if e.op == "merge"][0]
    assert (merge.entity_id, merge.related_id, merge.actor) == (a, b, "alice")
    assert merge.detail["points"] == [f"phone:{P1}"]
    with pytest.raises(IdentityError):
        store.approve(T, item, actor="alice")                                          # already decided


def test_unmerge_restores_the_dropped_entity_and_remembers_they_are_different(store):
    a, b = _two_people(store)
    store.merge(T, a, b, actor="alice")
    store.observe(T, points=[CP.email(E1), CP.phone(P2)])                              # a later attachment stays with the survivor
    assert store.unmerge(T, b, actor="alice") == b
    assert store.find(T, CP.phone(P1)) == b and store.find(T, CP.email(E1)) == a and store.find(T, CP.phone(P2)) == a
    assert store.get(T, b).aliases == ("Patricia",)
    with pytest.raises(IdentityError):
        store.merge(T, a, b, actor="alice")                                            # a person said they differ
    store.merge(T, a, b, actor="alice", override_distinct=True)
    assert [e.op for e in store.lineage(T, a)].count("merge") == 2


def test_split_carves_points_out_and_records_the_two_as_different(store):
    a = _ent(store, T, CP.email(E1))
    store.observe(T, points=[CP.email(E1), CP.phone(P1)])
    new = store.split(T, a, points=[CP.phone(P1)], actor="alice", reason="a shared phone")
    assert store.find(T, CP.phone(P1)) == new and store.find(T, CP.email(E1)) == a
    with pytest.raises(IdentityError):
        store.split(T, a, points=[CP.phone(P2)], actor="alice")                        # not the entity's
    with pytest.raises(IdentityError):
        store.split(T, a, points=[CP.email(E1)], actor="system")
    # the observation that created the confusion now conflicts instead of being asked again
    assert store.observe(T, points=[CP.email(E1), CP.phone(P1)]).state == "conflict"
    assert store.parked(T) == []


def test_separate_makes_a_new_entity_for_what_is_new_and_remembers(store):
    a, b = _two_people(store)
    item = store.observe(T, points=[CP.email(E1), CP.phone(P1), CP.email(E2)]).parked_item
    new = store.separate(T, item, actor="alice")
    assert store.find(T, CP.email(E2)) == new and new not in (a, b)
    assert store.find(T, CP.email(E1)) == a and store.find(T, CP.phone(P1)) == b
    assert store.observe(T, points=[CP.email(E1), CP.phone(P1)]).state == "conflict"


def test_dismiss_discards_the_observation(store):
    _two_people(store)
    item = store.observe(T, points=[CP.email(E1), CP.phone(P1), CP.email(E2)]).parked_item
    store.dismiss(T, item, actor="alice")
    assert store.find(T, CP.email(E2)) is None
    assert store.parked(T) == [] and len(store.parked(T, "dismissed")) == 1


def test_a_merge_needs_a_named_person(store):
    a, b = _two_people(store)
    for who in ("", "  ", "system"):
        with pytest.raises(IdentityError):
            store.merge(T, a, b, actor=who)
    with pytest.raises(IdentityError):
        store.merge(T, a, a, actor="alice")


def test_lineage_is_append_only(store):
    _ent(store, T, CP.email(E1))
    c = sqlite3.connect(store.path)
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("UPDATE lineage SET actor='x'")
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("DELETE FROM lineage")
    c.close()


# ── tenants ──
def test_tenants_are_isolated_in_every_direction(store):
    a = _ent(store, T, CP.email(E1))
    b = _ent(store, U, CP.email(E1))
    assert a != b
    assert store.find(T, CP.email(E1)) == a and store.find(U, CP.email(E1)) == b
    assert store.get(U, a) is None and store.get(T, b) is None
    assert store.entities(T) == [a] and store.entities(U) == [b]
    with pytest.raises(IdentityError):
        store.merge(T, a, b, actor="alice")                                            # b is not in tenant T
    item = None
    _ent(store, T, CP.phone(P1))
    item = store.observe(T, points=[CP.email(E1), CP.phone(P1)]).parked_item
    assert store.parked(U) == []
    with pytest.raises(IdentityError):
        store.approve(U, item, actor="alice")
    store.bind(T, a, "twenty", "x-1")
    assert store.find_binding(U, "twenty", "x-1") is None
    store.bind(U, b, "twenty", "x-1")                                                  # the same native id in another tenant
    assert store.lineage(U, a) == []


# ── persistence ──
def test_everything_survives_a_restart(tmp_path):
    path = str(tmp_path / "identity.db")
    s = open_identity_store(path)
    a = s.observe(T, points=[CP.email(E1), CP.phone(P1)], bindings=[("twenty", "p-1")], name="Pat").entity_id
    b = s.observe(T, points=[CP.phone(P2)]).entity_id
    item = s.observe(T, points=[CP.email(E1), CP.phone(P2)]).parked_item
    s.close()
    s2 = open_identity_store(path)
    assert s2.find(T, CP.email(E1)) == a and s2.find_binding(T, "twenty", "p-1") == a
    assert s2.get(T, a).aliases == ("Pat",)
    assert [p.item_id for p in s2.parked(T)] == [item]
    s2.approve(T, item, actor="alice", keep=a)
    s2.close()
    s3 = open_identity_store(path)
    assert s3.find(T, CP.phone(P2)) == a and s3.get(T, b).entity_id == a
    assert [e.op for e in s3.lineage(T, a)][-2:] == ["merge", "attach"] or "merge" in [e.op for e in s3.lineage(T, a)]
    s3.close()


def test_concurrent_observations_of_one_new_contact_make_one_entity(tmp_path):
    s = open_identity_store(str(tmp_path / "identity.db"))
    out, errs = [], []

    def go():
        try:
            out.append(s.observe(T, points=[CP.email(E1)]).entity_id)
        except Exception as e:                                   # pragma: no cover
            errs.append(e)
    ts = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs and len(set(out)) == 1 and len(s.entities(T)) == 1
    s.close()


# ── erasure ──
def test_erasure_removes_the_subject_and_leaves_no_remnant(store, tmp_path):
    a = store.observe(T, points=[CP.email(E1), CP.phone(P1)], bindings=[("twenty", "p-1")], name="Pat Doe", evidence_ref="form-77").entity_id
    other = _ent(store, T, CP.email("lee@else.example"), name="Lee")
    store.observe(T, points=[CP.email(E1), CP.phone(P2)])                 # more history about the subject
    park_other = _ent(store, T, CP.phone("+14155550000"))
    store.observe(T, points=[CP.email("lee@else.example"), CP.phone("+14155550000")])   # parked, about two others
    store.observe(T, points=[CP.phone(P1), CP.email("brand-new@x.example")])            # parked about the subject
    needles = [E1, P1, P2, "Pat Doe", "form-77", "p-1"]
    before = store.find_remnants(needles)
    assert {r.needle for r in before} >= {E1, P1, "Pat Doe"}                              # the check can see them
    assert any(r.where.startswith("file:") for r in before)                                  # ... in the files too, not only the tables

    report = store.erase(T, CP.email(E1), actor="dpo", reason="request 12")
    assert a in report.entities and report.points >= 3 and report.bindings == 1 and report.parked >= 1
    assert store.find(T, CP.email(E1)) is None and store.find(T, CP.phone(P1)) is None
    assert store.get(T, a) is None and store.find_binding(T, "twenty", "p-1") is None
    assert store.find_remnants(needles) == []                                              # tables and files, wal included
    assert store.find_remnants(["brand-new@x.example"]) == []                              # what was parked about them goes too
    # the others are untouched
    assert store.find(T, CP.email("lee@else.example")) == other and store.get(T, other).aliases == ("Lee",)
    assert any(i.entity_ids and set(i.entity_ids) == {other, park_other} for i in store.parked(T))
    # a tombstone and a lineage with no personal data
    assert [e.op for e in store.lineage(T, a)][-1] == "erase" and all(e.detail is None for e in store.lineage(T, a))
    c = sqlite3.connect(store.path)
    assert c.execute("SELECT status, name FROM entities WHERE entity_id=?", (a,)).fetchone() == ("erased", "")
    c.close()


def test_erasure_takes_everything_merged_into_the_subject(store):
    a, b = _ent(store, T, CP.email(E1), name="Pat"), _ent(store, T, CP.phone(P1), name="Patricia")
    store.merge(T, a, b, actor="alice")
    rep = store.erase(T, CP.phone(P1), actor="dpo")
    assert set(rep.entities) == {a, b}
    assert store.find_remnants([E1, P1, "Pat", "Patricia"], include_files=True) == []
    with pytest.raises(IdentityError):
        store.unmerge(T, b, actor="alice")


def test_erasure_by_entity_id_and_the_subject_returning_is_a_new_entity(store):
    a = _ent(store, T, CP.email(E1))
    store.erase(T, a, actor="dpo")
    again = store.observe(T, points=[CP.email(E1)])
    assert again.state == "created" and again.entity_id != a


def test_erasure_is_per_tenant_and_needs_an_actor_and_a_subject(store):
    a, b = _ent(store, T, CP.email(E1)), _ent(store, U, CP.email(E1))
    with pytest.raises(IdentityError):
        store.erase(T, CP.email(E1), actor="system")
    with pytest.raises(IdentityError):
        store.erase(T, CP.email("nobody@example.org"), actor="dpo")
    with pytest.raises(IdentityError):
        store.erase(U, a, actor="dpo")                                        # an id from another tenant is no subject here
    store.erase(T, CP.email(E1), actor="dpo")
    assert store.find(U, CP.email(E1)) == b


def test_an_approval_that_involves_an_erased_entity_is_refused(store):
    a, b = _two_people(store)
    item = store.observe(T, points=[CP.email(E1), CP.phone(P1)]).parked_item
    store.erase(T, CP.email(E1), actor="dpo")
    assert store.parked(T) == []                                                # the item about them is gone
    with pytest.raises(IdentityError):
        store.approve(T, item, actor="alice")


# ── the world IdentityGraph surface ──
def test_the_tenant_view_behaves_like_the_in_memory_identity_graph(store):
    mem, view = IdentityGraph(), store.graph(T)
    for g in (mem, view):
        g.register("cust-1", "twenty", "tw-1")
        g.register("cust-1", "lago", "lg-1")
        g.register("cust-2", "twenty", "tw-2")
    for e in ("cust-1", "cust-2", "cust-3"):
        for app in ("twenty", "lago", "erpnext"):
            assert view.resolve(e, app) == mem.resolve(e, app)
        assert view.projections(e) == mem.projections(e)
    assert view.reverse("twenty", "tw-2") == mem.reverse("twenty", "tw-2") == "cust-2"
    assert view.reverse("twenty", "nope") is None and mem.reverse("twenty", "nope") is None
    assert view.derive("cust-9", "lago") == mem.derive("cust-9", "lago")
    view.register("cust-1", "twenty", "tw-1b")                                   # same overwrite semantics per (entity, app)
    mem.register("cust-1", "twenty", "tw-1b")
    assert view.projections("cust-1") == mem.projections("cust-1")


def test_the_view_refuses_a_native_id_that_belongs_to_another_entity_and_is_tenant_scoped(store):
    v, w = store.graph(T), store.graph(U)
    v.register("cust-1", "twenty", "tw-1")
    with pytest.raises(BindingConflict):
        v.register("cust-2", "twenty", "tw-1")
    assert w.reverse("twenty", "tw-1") is None
    w.register("cust-2", "twenty", "tw-1")


# ── promoted objects ──
def test_a_promoted_object_is_observed_through_its_contact_points_and_provider_binding(store):
    lead = Lead(tenant=T, provenance=Provenance("twenty", "lead-9", evidence_refs=("evid-1",)), email="Pat@Example.org", phone="+14155550100",
                name="Pat")
    r = store.observe_object(T, lead)
    assert r.state == "created"
    assert store.find_binding(T, "twenty", "lead-9") == r.entity_id and store.find(T, CP.phone(P1)) == r.entity_id
    bad = Lead(tenant=T, provenance=Provenance("hubspot", "h-1"), email="not-an-email", name="X")
    r2 = store.observe_object(T, bad)
    assert r2.rejected == ("not-an-email",) and r2.state == "created"                # keyed on the binding alone


# ── no graph package needed ──
def test_the_store_works_without_the_graph_package_installed(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "runtime_contracts.graph", None)         # any import of it now raises ImportError
    mod = importlib.reload(ig)
    try:
        s = mod.open_identity_store(str(tmp_path / "i.db"))
        assert s.observe(T, points=[CP.email(E1)]).state == "created"
        s.close()
    finally:
        monkeypatch.undo()
        importlib.reload(ig)


def test_the_module_does_not_import_the_graph_package():
    src = open(ig.__file__).read()
    code = "\n".join(l for l in src.splitlines() if l.lstrip().startswith(("import ", "from ")))
    assert "runtime_contracts.graph" not in code
