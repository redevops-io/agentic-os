"""What memory derived from a registered document source ends with that registration; what the person wrote and what only records events stays.

Revocation paths exercised: removing the source, signing out, and the app starting again (nothing is live). Session graphs stay separate stores (tests/test_relationship_memory_core.py).
"""
from __future__ import annotations

import json

import pytest

from tests._desktop_world import DesktopWorld
from tests._relmem_helpers import needs_graph
from tests.test_relationship_memory_kinds import EV, all_bytes

pytestmark = needs_graph
M = "/api/memory/relations"


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def on(w, *cats):
    for c in cats:
        assert w.post(f"{M}/categories/{c}/enabled", {"enabled": True}).status_code == 200


def items(w, cat):
    return w.get(f"{M}/{cat}/items").json()["items"]


def setup(w):
    on(w, "preferences", "workflow_history", "evidence_relationships", "runtime_learning")
    assert w.register(w.folder("notes", {"contract.md": "# contract\nSection 7.2 is an exception to 7.1.\n"})).status_code == 200
    sid = w.listing()[0]["source_id"]
    mem = w.app.state.relationship_memory
    w.post("/api/context/entries", {"kind": "preference", "key": "followup.owner", "value": "Quokka Partners"})
    mem.record_applied([{"step_id": "s1", "rule_id": "won-deal", "rule_title": "Won", "app": "crm", "collection": "tasks", "record_id": "rec_fu_1",
                         "trigger": {"app": "crm", "collection": "deals", "record_id": "deal-1"}, "proposal_id": "fp_1", "values_digest": "d" * 64}])
    out = mem.record_evidence_relationship(**{**EV, "source_id": sid, "src_label": "clause Walrus seven point two"})
    assert out["recorded"]
    mem.record_learning(learned="exceptions in this contract are rare", reason="read from the document the person registered", evidence_ref=out["source_id"],
                        extractor_id="r", extractor_version="1", subject="rule/won-deal")
    return sid, out["source_id"]


def survivors(w):
    return ({i["relation_type"] for i in items(w, "preferences")}, len(items(w, "workflow_history")), len(items(w, "evidence_relationships")), len(items(w, "runtime_learning")))


def test_removing_the_source_deletes_what_was_derived_from_it_and_the_notes_that_cite_it_and_nothing_else(w):
    sid, stored = setup(w)
    assert survivors(w)[1:] == (2, 1, 2)
    assert w.remove(sid).status_code == 200
    prefs, episodic, evidence, learned = survivors(w)
    assert (evidence, learned) == (0, 0)                                                      # derived evidence and the learned notes citing it are gone
    assert prefs == {"core.prefers", "x-agentic-os.preferred_for"} and episodic == 2          # what the person wrote, and the record of events, stay
    mem = w.app.state.relationship_memory
    assert mem.scan_directory(["Walrus seven point two", "exceptions in this contract", stored, "7.2 is an exception"]) == [] and b"Walrus" not in all_bytes(mem)
    assert any(json.loads(l)["event"] == "source_revoked" for l in mem.audit_path.read_text().splitlines())
    assert b"Quokka Partners" in all_bytes(mem)


def test_signing_out_ends_the_registration_and_with_it_the_derived_items(w):
    sid, _ = setup(w)
    w.signout()
    c, csrf = w.session()
    assert c.get(f"{M}/evidence_relationships/items").json()["total"] == 0 and c.get(f"{M}/runtime_learning/items").json()["total"] == 0
    assert c.get(f"{M}/workflow_history/items").json()["total"] == 2 and c.get(f"{M}/preferences/items").json()["total"] == 2


def test_after_a_restart_nothing_is_live_so_leftover_evidence_items_are_removed_at_start(w):
    sid, stored = setup(w)
    mem = w.app.state.relationship_memory
    mem.record_learning(learned="a second note", reason="read from the registered document", evidence_ref=stored, extractor_id="r", extractor_version="1")
    w.restart()                                                                               # a new app: no registration survives a restart
    assert w.get(f"{M}/evidence_relationships/items").json()["total"] == 0 and w.get(f"{M}/runtime_learning/items").json()["total"] == 0
    assert w.get(f"{M}/workflow_history/items").json()["total"] == 2 and w.get(f"{M}/preferences/items").json()["total"] == 2


def test_items_the_person_imported_and_switched_on_themselves_survive_a_revocation(w):
    sid, _ = setup(w)
    mem = w.app.state.relationship_memory
    pack = mem.export_pack("evidence_relationships")
    mem.delete("evidence_relationships", everything=True)
    done = mem.import_pack("evidence_relationships", pack)
    mem.activate("evidence_relationships", done["edge_ids"], reason="my own export, kept on purpose")
    assert len(items(w, "evidence_relationships")) == 1
    assert w.remove(sid).status_code == 200
    assert len(items(w, "evidence_relationships")) == 1                                      # explicitly imported and activated by the person: theirs
    assert mem.purge_unauthorized_evidence() == 0


def test_source_revoked_only_touches_the_source_it_names_and_is_idempotent(w):
    sid, _ = setup(w)
    mem = w.app.state.relationship_memory
    assert w.authority.is_live_source(sid) and not w.authority.is_live_source("src-nope")
    assert mem.source_revoked("src-nope")["edges_removed"] == 0 and len(items(w, "evidence_relationships")) == 1
    assert mem.source_revoked(sid)["edges_removed"] == 1 and mem.source_revoked(sid)["edges_removed"] == 0


def test_a_failing_memory_never_blocks_the_revocation(w, monkeypatch):
    sid, _ = setup(w)
    monkeypatch.setattr(w.app.state.relationship_memory, "scan_directory", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert w.remove(sid).status_code == 200 and w.listing() == []
