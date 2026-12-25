"""Owner decision D6 (2026-12-25): a contract figure is withheld when a part the app could not read may bear on it, and shown when every
such part is demonstrably unrelated (agentic_os/knowledge/coverage.py, THE RELEVANCE RULE).

"For authoritative document-derived figures, incomplete access could conceal an amendment, superseding agreement or contradictory
evidence. A disclaimer alone does not make a potentially outdated figure safe to present as current."

Each case checks what the person reads (the reply's text), not only a status: which figure is withheld and why, what was searched, what
was not, and what to do; and that a withheld figure appears nowhere in the reply.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from agentic_os.knowledge import coverage

needs_non_root = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a mode-000 folder")
Q = "What Monthly Fee applies under the Master Services Agreement?"
#: the contract of the figures asked about, as the answer names it beside each figure (coverage.contract_words)
MSA_OF = "MASTER SERVICES AGREEMENT, Dunmore Retail plc and Ivel Freight Ltd"


@pytest.fixture
def world(tmp_path, monkeypatch):
    pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")
    from agentic_os.knowledge import facts
    from tests._desktop_world import DesktopWorld
    facts.forget_readers()
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def _fixtures():
    from tests.test_contract_facts_consumer import A1, CORBEL, MSA, _amendment, ask, facts_of
    return SimpleNamespace(A1=A1, CORBEL=CORBEL, MSA=MSA, amendment=_amendment, ask=ask, facts_of=facts_of)


def _withheld_everywhere(reply, *values):
    blob = json.dumps(reply)
    for v in values:
        assert v not in blob, f"{v} appears in the reply although it is withheld"
    assert reply.get("resolution") is None or not any(v in json.dumps(reply["resolution"]) for v in values)


def _contracts(w, fx, name="Documents"):
    a = w.folder(name, {"B0_Master_Services_Agreement.txt": fx.MSA, "A1_Amendment_No_1.txt": fx.A1})
    assert w.register(a).status_code == 200
    return a


# ── wholly unreadable ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_wholly_unreadable_folder_that_may_hold_an_amendment_withholds_the_figure_and_says_why_what_was_searched_and_what_to_do(world, monkeypatch):
    from tests.test_folder_access import denying
    fx = _fixtures()
    _contracts(world, fx)
    b = world.folder("QA-Denied", {"notes.md": "# notes\n\nNothing about fees here.\n"})
    assert world.register(b).status_code == 200
    assert fx.facts_of(fx.ask(world, Q))["monthly fee"]["value"] == "USD 16400"        # control: both readable
    with monkeypatch.context() as m:
        denying(m, b)
        reply = fx.ask(world, Q)
    text = reply["text"]
    fee = fx.facts_of(reply)["monthly fee"]
    assert fee["presentable"] is False and fee["value"] is None and fee["reasons"] == ["access_incomplete"]
    assert fee["withheld_reason"] == ("not shown because QA-Denied could not be read, and what was not read could contain a later amendment "
                                      "or a superseding agreement of this contract")
    assert f"MONTHLY FEE ({MSA_OF}): withheld as of " in text and fee["withheld_reason"] in text
    _withheld_everywhere(reply, "16400", "47200")
    # what was searched, what was not, and what to do (the access fix in this platform's words)
    assert "Searched in full: Documents (this session only)." in text
    assert "Not searched: QA-Denied, because the app cannot read it now." in text and "Change the folder's permissions" in text
    # W-1 kept: the readable folder still answers; never "no folder is registered"
    assert any(c.get("source", "").startswith("Documents") for c in reply["citations"])
    assert "No folder is registered" not in text and "changed twice" not in text
    # the record a screen draws when no figure is shown: the folder listed as not read at all, with what to do
    part = reply["contract_facts_partial"]
    assert {"folder": "QA-Denied", "file": "all of it", "why": "denied", "why_words": "the app cannot read it now"} in part["unread"]
    assert "Change the folder's permissions" in part["recovery"]
    assert reply["verdict"]["withheld_all"] == "not_indexed"
    cov = reply["coverage"]
    assert cov["rule"] == coverage.RULE and cov["complete"] is False and cov["not_read"][0]["folder"] == "QA-Denied"
    assert {w["slot"] for w in cov["withheld"]} >= {f"MONTHLY FEE ({MSA_OF})"} and not cov["shown_despite"]
    assert cov["withheld"][0]["because"][0]["related"] == "nothing shows it cannot hold a document of this contract"


def test_a_wholly_unreadable_folder_of_another_counterparty_lets_the_verified_figure_through_and_still_says_what_was_not_searched(world, monkeypatch):
    from tests.test_folder_access import denying
    fx = _fixtures()
    _contracts(world, fx)
    c = world.folder("Corbel", {"B0_Corbel_MSA.txt": fx.CORBEL})
    assert world.register(c).status_code == 200
    with monkeypatch.context() as m:
        denying(m, c)
        reply = fx.ask(world, Q)
    text = reply["text"]
    fees = [f for f in reply["contract_facts"]["facts"] if f["slot"].casefold() == "monthly fee"]
    assert [f["value"] for f in fees] == ["USD 16400"] and fees[0]["presentable"] is True
    assert reply["resolution"] is not None and reply["verdict"]["withheld_all"] is None
    assert f"MONTHLY FEE ({MSA_OF}): in force as of " in text
    assert (f"MONTHLY FEE ({MSA_OF}) is shown although Corbel could not be read: Corbel: its name names Corbel Media Ltd, a party to another contract, "
            "and none of this contract's parties, and no document the app read there names a party to this contract.") in text
    assert "Not searched: Corbel, because the app cannot read it now." in text
    assert "contract_facts_partial" not in reply
    shown = {s["slot"]: s for s in reply["coverage"]["shown_despite"]}
    assert shown[f"MONTHLY FEE ({MSA_OF})"]["unrelated"][0]["folder"] == "Corbel"


def test_a_folder_named_for_another_counterparty_whose_last_reading_held_an_amendment_of_this_contract_withholds_the_figure(world, monkeypatch):
    """Rule 3: the name alone is not enough; a document the app read there between this contract's parties makes it related."""
    from tests.test_folder_access import denying
    fx = _fixtures()
    _contracts(world, fx)
    a2 = fx.amendment(2, "2023-02-15", "The Monthly Fee is amended to read USD 17100 in the Agreement.")
    c = world.folder("Corbel", {"B0_Corbel_MSA.txt": fx.CORBEL, "A2_Amendment_No_2.txt": a2})
    assert world.register(c).status_code == 200
    with monkeypatch.context() as m:
        denying(m, c)
        reply = fx.ask(world, Q)
    fee = fx.facts_of(reply)["monthly fee"]
    assert fee["value"] is None and "not shown because Corbel could not be read" in reply["text"]
    _withheld_everywhere(reply, "16400", "17100")
    because = {w["slot"]: w["because"][0]["related"] for w in reply["coverage"]["withheld"]}
    assert because[f"MONTHLY FEE ({MSA_OF})"].startswith("a document read there (A2_Amendment_No_2.txt) changes, replaces or moves an agreement")


def test_a_folder_whose_name_shares_a_word_with_this_contracts_parties_withholds_the_figure(world, monkeypatch):
    from tests.test_folder_access import denying
    fx = _fixtures()
    _contracts(world, fx)
    c = world.folder("Corbel-Ivel", {"B0_Corbel_MSA.txt": fx.CORBEL})
    assert world.register(c).status_code == 200
    with monkeypatch.context() as m:
        denying(m, c)
        reply = fx.ask(world, Q)
    assert fx.facts_of(reply)["monthly fee"]["value"] is None
    because = {w["slot"]: w["because"][0]["related"] for w in reply["coverage"]["withheld"]}
    assert because[f"MONTHLY FEE ({MSA_OF})"].startswith("its name, or the name of a folder it is in, shares a word with the name of a party")


# ── partially locked ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
@needs_non_root
def test_a_locked_part_that_may_hold_an_amendment_withholds_the_figure_and_names_the_part_and_the_fix(world):
    fx = _fixtures()
    _contracts(world, fx)
    b = world.folder("Mixed", {"notes.md": "# notes\n\nNothing about fees here.\n"})
    (b / "private").mkdir()
    (b / "private" / "x.md").write_text("x\n")
    os.chmod(b / "private", 0)
    try:
        assert world.register(b).status_code == 200
        reply = fx.ask(world, Q)
    finally:
        os.chmod(b / "private", 0o700)
    text = reply["text"]
    fee = fx.facts_of(reply)["monthly fee"]
    assert fee["value"] is None and fee["withheld_reason"].startswith("not shown because private/ in Mixed (this session only) was not read")
    _withheld_everywhere(reply, "16400", "47200")
    assert "Not read in Mixed (this session only): private/ (it could not be opened)." in text
    assert "nothing from that folder is quoted" in text and "Searched in full: Documents (this session only)." in text
    assert "The app cannot read this folder" in text                       # the access fix for the locked part (folder_access.explain)
    assert any(c.get("source", "").startswith("Documents") for c in reply["citations"])
    assert not any(c.get("source", "").startswith("Mixed") for c in reply["citations"])
    assert [u["file"] for u in reply["contract_facts_partial"]["unread"]] == ["private/"]


@needs_non_root
def test_a_locked_subfolder_named_for_another_counterparty_lets_the_verified_figure_through(world):
    fx = _fixtures()
    _contracts(world, fx)
    b = world.folder("Archive", {"B0_Corbel_MSA.txt": fx.CORBEL})
    (b / "Corbel").mkdir()
    (b / "Corbel" / "renewal.md").write_text("x\n")
    os.chmod(b / "Corbel", 0)
    try:
        assert world.register(b).status_code == 200
        reply = fx.ask(world, Q)
    finally:
        os.chmod(b / "Corbel", 0o700)
    text = reply["text"]
    fees = [f for f in reply["contract_facts"]["facts"] if f["slot"].casefold() == "monthly fee"]
    assert [f["value"] for f in fees] == ["USD 16400"]
    assert f"MONTHLY FEE ({MSA_OF}) is shown although Corbel/ in Archive (this session only) was not read" in text
    assert "Not read in Archive (this session only): Corbel/ (it could not be opened)." in text
    assert not any(c.get("source", "").startswith("Archive") for c in reply["citations"])     # KN-5: that folder is still not quoted


@needs_non_root
def test_a_locked_part_in_the_same_folder_as_the_contract_never_lets_a_figure_through(world):
    fx = _fixtures()
    a = world.folder("Documents", {"B0_Master_Services_Agreement.txt": fx.MSA, "A1_Amendment_No_1.txt": fx.A1})
    (a / "Corbel").mkdir()
    (a / "Corbel" / "x.md").write_text("x\n")
    os.chmod(a / "Corbel", 0)
    try:
        assert world.register(a).status_code == 200
        reply = fx.ask(world, Q)
    finally:
        os.chmod(a / "Corbel", 0o700)
    _withheld_everywhere(reply, "16400", "47200")
    assert "Not read in Documents (this session only): Corbel/" in reply["text"]


# ── an agent and the export say the same ──────────────────────────────────────────────────────────────────────────────────────────
def test_an_agent_is_told_which_figure_is_withheld_because_a_folder_it_may_read_cannot_be_read_now(world, monkeypatch):
    from tests.test_contract_facts_consumer import agent_search, agent_view
    from tests.test_folder_access import denying
    fx = _fixtures()
    _contracts(world, fx)
    b = world.folder("QA-Denied", {"notes.md": "# notes\n"})
    assert world.register(b).status_code == 200
    agent = agent_view(world)
    assert "16400" in json.dumps(agent_search(agent, "Monthly Fee Master Services Agreement"))      # control
    with monkeypatch.context() as m:
        denying(m, b)
        out = agent_search(agent, "Monthly Fee Master Services Agreement")
    _withheld_everywhere(out, "16400", "47200")
    assert out["coverage"]["not_read"][0]["folder"] == "QA-Denied"
    assert any("not shown because QA-Denied could not be read" in line for line in out["facts"])
    assert out["withheld"]["reason"] == "not_indexed" and "Change the folder's permissions" in out["withheld"]["recovery"]


def test_the_answer_export_carries_the_same_coverage(world, monkeypatch):
    from tests.test_folder_access import denying
    fx = _fixtures()
    _contracts(world, fx)
    b = world.folder("QA-Denied", {"notes.md": "# notes\n"})
    assert world.register(b).status_code == 200
    with monkeypatch.context() as m:
        denying(m, b)
        r = world.post("/api/knowledge/answer-export", {"project": "main", "question": Q})
    assert r.status_code == 200, r.text
    out = r.json()
    _withheld_everywhere(out, "16400", "47200")
    assert out["coverage"]["withheld"] and out["verdict"]["withheld_all"] == "not_indexed"


# ── the rule itself (no Context Runtime) ──────────────────────────────────────────────────────────────────────────────────────────
class _FI:
    def __init__(self, reg, docs, unread=()):
        self.registration_id, self._docs, self._unread = reg, docs, tuple(unread)

    def instruments(self):
        return self._docs

    def unread(self):
        return self._unread

    def unread_files(self):
        return [(f, "unreadable") for f in self._unread]


class _Indexer:
    def __init__(self, by_sid):
        self.by_sid = by_sid

    def facts_of(self, pid, sid):
        return self.by_sid.get(sid)


def _fact(reg="r-a", path="B0.txt"):
    ev = SimpleNamespace(scope=SimpleNamespace(subject=reg), span=SimpleNamespace(locator=path), ref=f"reg:{reg}/{path}@x#1")
    return SimpleNamespace(slot=SimpleNamespace(ref="fam:x#slot:monthly fee", label="Monthly Fee"), evidence=[ev])


DUNMORE = [("B0.txt", "base", "MSA", ("Dunmore Retail plc", "Ivel Freight Ltd"))]
CORBEL_DOCS = [("C0.txt", "base", "MSA", ("Corbel Media Ltd", "Fenwick Tools plc"))]


def _judge(tmp_path, monkeypatch, lost_docs, lost_name="Corbel", lost_loc=None, a_loc=None, a_docs=DUNMORE, lost_unread=(), more_docs=None):
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    a_loc = a_loc or str(tmp_path / "Documents")
    lost_loc = lost_loc if lost_loc is not None else str(tmp_path / lost_name)
    idx = _Indexer({"a": _FI("r-a", list(a_docs) + list(more_docs or [])), "c": _FI("r-c", lost_docs, lost_unread)})
    scope = coverage.Scope(readable=[(None, "main", "a", "Documents")], locations={"a": a_loc}, project="main",
                           lost=[{"source_id": "c", "name": lost_name, "location": lost_loc, "access": {"state": "denied", "reason": "denied"}}])
    parts = coverage.parts_of(idx, scope)
    return coverage.judge([_fact()], parts, idx, scope)


def test_rule_another_counterpartys_folder_read_in_full_is_unrelated(tmp_path, monkeypatch):
    j = _judge(tmp_path, monkeypatch, CORBEL_DOCS)
    assert "fam:x#slot:monthly fee" in j.allowed and not j.withheld


@pytest.mark.parametrize("case, kw, why", [
    ("no party in its name", {"lost_name": "scans"}, "nothing shows it cannot hold"),
    ("never read", {"lost_docs": None}, "the app has no reading of that folder"),
    ("a reading that found nothing", {"lost_docs": []}, "found no document in it"),
    ("a novation that names one of this contract's parties", {"lost_name": "NewCo", "lost_docs": [("N.txt", "other", "Novation Agreement",
                                                                                                  ("Ivel Freight Ltd", "NewCo Ltd"))]},
     "names a party to this contract"),
    ("a generic first word only", {"lost_name": "Old contracts", "lost_docs": [("L.txt", "other", "Letter", ())],
                                   "more_docs": [("O.txt", "base", "MSA", ("Old Mutual plc", "Fenwick Tools plc"))]},
     "nothing shows it cannot hold"),
    ("last reading incomplete", {"lost_unread": ("big.pdf",)}, "last reading of that folder was not complete"),
    ("a contract without parties", {"lost_docs": [("X.txt", "amendment", "Amendment", ())]}, "does not name its parties"),
    ("the contract's parties unknown", {"a_docs": [("B0.txt", "base", "MSA", ())]}, "do not name the contract's parties"),
    ("place on disk unknown", {"lost_loc": ""}, "where that folder is on disk is not known"),
    ("folders inside one another", {"lost_loc": "INSIDE"}, "contain one another"),
])
def test_rule_whatever_cannot_be_established_is_related(tmp_path, monkeypatch, case, kw, why):
    kw = dict(kw)
    lost_docs = kw.pop("lost_docs", CORBEL_DOCS)
    kw.setdefault("lost_name", None)
    if kw["lost_name"] is None:
        kw.pop("lost_name")
    if kw.get("lost_loc") == "INSIDE":
        kw["lost_loc"] = str(tmp_path / "Documents" / "Corbel")
    j = _judge(tmp_path, monkeypatch, lost_docs, **kw)
    hits = j.withheld.get("fam:x#slot:monthly fee")
    assert hits and why in hits[0][1], (case, hits)
    assert j.reason("fam:x#slot:monthly fee").startswith(f"not shown because {kw.get('lost_name', 'Corbel')} could not be read")


def test_rule_a_successor_agreement_with_the_readers_own_organisation_is_related(tmp_path, monkeypatch):
    """The reader is Dunmore (a party to both contracts read). A restatement between Dunmore and a successor of Ivel, in a folder named
    for the successor, names the reader's own organisation only: as an instrument that replaces an agreement, that is enough to relate it."""
    own_too = [("G.txt", "base", "MSA", ("Dunmore Retail plc", "Globex Corporation")), ("I.txt", "base", "MSA", ("Dunmore Retail plc", "Initech Ltd"))]
    j = _judge(tmp_path, monkeypatch, [("R.txt", "restatement", "Amended and Restated MSA", ("Dunmore Retail plc", "Hooli Inc"))],
               lost_name="Hooli", more_docs=own_too)
    assert "changes, replaces or moves an agreement" in j.withheld["fam:x#slot:monthly fee"][0][1]


def test_rule_another_contract_of_the_readers_own_organisation_is_unrelated_and_its_name_counts_in_full_or_by_a_distinctive_first_word(tmp_path, monkeypatch):
    globex = [("G.txt", "base", "Supply Agreement", ("Dunmore Retail plc", "Globex Corporation"))]
    initech = [("I.txt", "base", "Lease", ("Dunmore Retail plc", "Initech Ltd"))]
    j = _judge(tmp_path, monkeypatch, globex, lost_name="Globex")                  # two contracts: whose organisation is shared is not known
    assert j.withheld.get("fam:x#slot:monthly fee")
    j = _judge(tmp_path, monkeypatch, globex, lost_name="Globex", more_docs=initech)  # three: own organisation Dunmore, excepted in rule 3
    assert "fam:x#slot:monthly fee" in j.allowed, j.withheld
    globex = globex + initech
    j = _judge(tmp_path, monkeypatch, [("M.txt", "base", "Card Services Agreement", ("Dunmore Retail plc", "Global Payments Inc"))], lost_name="Global",
               more_docs=globex)
    assert j.withheld.get("fam:x#slot:monthly fee")                               # "global" alone is a common word
    j = _judge(tmp_path, monkeypatch, [("M.txt", "base", "Card Services Agreement", ("Dunmore Retail plc", "Global Payments Inc"))], lost_name="Global Payments",
               more_docs=globex)
    assert "fam:x#slot:monthly fee" in j.allowed                                   # the full name counts


THREE = [("G.txt", "base", "MSA", ("Dunmore Retail plc", "Globex Corporation")), ("I.txt", "base", "MSA", ("Dunmore Retail plc", "Initech Ltd"))]


def test_rule_a_counterparty_without_a_distinctive_name_is_related(tmp_path, monkeypatch):
    """Review N1: "HP Inc" has no word the rule can look for, so nothing can show a folder does not hold its documents."""
    hp = [("B0.txt", "base", "Master Services Agreement", ("Dunmore Retail plc", "HP Inc"))]
    j = _judge(tmp_path, monkeypatch, [("H.txt", "base", "Master Services Agreement", ("Dunmore Retail plc", "HP Inc"))], a_docs=hp, more_docs=THREE)
    assert "no name the app can look for" in j.withheld["fam:x#slot:monthly fee"][0][1]


def test_rule_a_same_titled_agreement_with_a_party_to_this_contract_is_related(tmp_path, monkeypatch):
    """Review N2: a new agreement with the same title between the reader's organisation and a successor may replace this one."""
    msa = [("B0.txt", "base", "Master Services Agreement", ("Dunmore Retail plc", "Ivel Freight Ltd"))]
    j = _judge(tmp_path, monkeypatch, [("S.txt", "base", "Master Services Agreement", ("Dunmore Retail plc", "Hooli Inc"))], lost_name="Hooli",
               a_docs=msa, more_docs=THREE)
    assert "has the title of this contract" in j.withheld["fam:x#slot:monthly fee"][0][1]
    j = _judge(tmp_path, monkeypatch, [("S.txt", "base", "Services Agreement", ("Dunmore Retail plc", "Hooli Inc"))], lost_name="Hooli",
               a_docs=msa, more_docs=THREE)
    assert j.withheld.get("fam:x#slot:monthly fee")                               # a shorter form of the same title
    j = _judge(tmp_path, monkeypatch, [("S.txt", "base", "Lease", ("Dunmore Retail plc", "Hooli Inc"))], lost_name="Hooli", a_docs=msa, more_docs=THREE)
    assert "fam:x#slot:monthly fee" in j.allowed                                   # control: another kind of agreement


def test_rule_a_vendor_word_inside_a_longer_folder_name_is_not_a_counterparty_name(tmp_path, monkeypatch):
    """Review N3: "Google Drive" is a sync folder, not the documents of Google LLC."""
    google = [("W.txt", "base", "Workspace Agreement", ("Dunmore Retail plc", "Google LLC"))]
    j = _judge(tmp_path, monkeypatch, [("N.txt", "other", "Notes", ())], lost_name="Google Drive", more_docs=THREE + google)
    assert j.withheld.get("fam:x#slot:monthly fee")
    j = _judge(tmp_path, monkeypatch, [("N.txt", "other", "Notes", ())], lost_name="Initech contracts", more_docs=THREE)
    assert "fam:x#slot:monthly fee" in j.allowed                                   # the word plus common words only


def test_a_failure_to_judge_withholds_every_figure_in_words_that_name_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(coverage, "parts_of", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    j = coverage.judge_or_withhold([_fact()], _Indexer({}), coverage.Scope())
    assert j.reason("fam:x#slot:monthly fee") == "not shown because the app could not check what it read against what it could not read"
    words = " ".join(coverage.sentences(j, {}, ["Documents"]))
    assert "could not check what it read" in words and "file" not in words and "Not read in" not in words


def test_rule_a_home_folder_named_like_a_counterparty_is_not_evidence(tmp_path, monkeypatch):
    """Only a folder's own name and the part's path may say whose documents it holds; the folders above it (a home folder is a person's
    name) only ever count against showing a figure."""
    j = _judge(tmp_path, monkeypatch, CORBEL_DOCS, lost_name="papers", lost_loc=str(tmp_path / "corbel" / "papers"))
    assert j.withheld.get("fam:x#slot:monthly fee")
    j = _judge(tmp_path, monkeypatch, CORBEL_DOCS, lost_name="Corbel", lost_loc=str(tmp_path / "dunmore" / "Corbel"))
    assert "shares a word" in j.withheld["fam:x#slot:monthly fee"][0][1]


def test_rule_an_incomplete_reading_is_always_related(tmp_path, monkeypatch):
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    idx = _Indexer({"a": _FI("r-a", DUNMORE), "b": _FI("r-b", CORBEL_DOCS, ("(indexing did not complete)",))})
    scope = coverage.Scope(readable=[(None, "main", "a", "Documents"), (None, "main", "b", "Corbel")], project="main",
                           locations={"a": str(tmp_path / "Documents"), "b": str(tmp_path / "Corbel")})
    j = coverage.judge([_fact()], coverage.parts_of(idx, scope), idx, scope)
    assert "did not complete" in j.withheld["fam:x#slot:monthly fee"][0][1]


def test_without_a_scope_every_part_is_related_fail_closed(tmp_path, monkeypatch):
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    idx = _Indexer({"a": _FI("r-a", DUNMORE), "b": _FI("r-b", CORBEL_DOCS, ("Corbel/",))})
    scope = coverage.Scope(readable=[(None, "main", "a", "Documents"), (None, "main", "b", "Archive")], project="main")   # no locations
    j = coverage.judge([_fact()], coverage.parts_of(idx, scope), idx, scope)
    assert "is on disk is not known" in j.withheld["fam:x#slot:monthly fee"][0][1]


def test_distinctive_names_ignore_legal_forms():
    assert coverage.distinctive("Dunmore Retail plc") == ["dunmore", "retail"]
    assert coverage.brand("The Globex Corporation") == "globex"
    assert coverage.brand("Ltd") == ""


def test_a_figure_a_folder_that_cannot_be_read_may_bear_on_cannot_be_reviewed_or_confirmed_either(world, monkeypatch):
    """The review card (a person confirming a model's reading) resolves the figure too: refused while what was not read may bear on it."""
    from tests.test_folder_access import denying
    fx = _fixtures()
    _contracts(world, fx)
    b = world.folder("QA-Denied", {"notes.md": "# notes\n"})
    assert world.register(b).status_code == 200
    slot = fx.facts_of(fx.ask(world, Q))["monthly fee"]["slot_ref"]
    with monkeypatch.context() as m:
        denying(m, b)
        r = world.get("/api/knowledge/fact-candidate", params={"slot": slot, "candidate": "reg:x/y@z#1", "fact_ref": slot,
                                                                "resolution_version": "0" * 64})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "not_indexed" and "not shown because QA-Denied could not be read" in json.dumps(detail)


# ── a figure withheld beside figures kept: the kept ones keep their checked decisions (D6 follow-up) ──────────────────────────────────
CORBEL_OF = "MASTER SERVICES AGREEMENT, Corbel Media Ltd and Fenwick Tools plc"


def _mixed(world, monkeypatch):
    """Two contracts with figures of the same names: Dunmore-Ivel (Documents) and Corbel-Fenwick (Fenwick). The folder "Corbel Media"
    cannot be read: its name shares a word with a party of the Corbel-Fenwick contract (related: those figures are withheld), and names
    Corbel Media Ltd, a party to another contract, and none of Dunmore-Ivel's (unrelated: those figures are shown)."""
    from tests.test_folder_access import denying
    fx = _fixtures()
    _contracts(world, fx)
    assert world.register(world.folder("Fenwick", {"B0_Corbel_MSA.txt": fx.CORBEL})).status_code == 200
    lost = world.folder("Corbel Media", {"B0_Corbel_MSA.txt": fx.CORBEL})
    assert world.register(lost).status_code == 200
    with monkeypatch.context() as m:
        denying(m, lost)
        return fx, fx.ask(world, Q)


def test_a_figure_withheld_beside_kept_ones_leaves_the_kept_ones_their_checked_decisions_and_the_withheld_one_nothing(world, monkeypatch):
    from runtime_contracts.graph.resolved import SlotRef

    from agentic_os.knowledge import decision_adapter, facts, facts_render
    real, whole = facts_render.kept_response, {}

    def spy(resolution, presented, withheld):
        whole.update(presented.verdicts)                       # the WHOLE response's verdicts, before the cut
        return real(resolution, presented, withheld)
    monkeypatch.setattr(facts_render, "kept_response", spy)
    fx, reply = _mixed(world, monkeypatch)
    cov = reply["coverage"]
    held = {w["fact_ref"] for w in cov["withheld"]}
    kept = {s["fact_ref"] for s in cov["shown_despite"]}
    assert held and kept and not held & kept
    env, verdict = reply["resolution"], reply["verdict"]
    # an envelope, with the kept figures only: no fact, decision, verdict, line or passage of a withheld one
    assert env is not None and verdict["withheld_all"] is None
    assert {SlotRef.from_dict(f["slot"]).ref for f in env["context"]["facts"]} == kept
    assert {d["fact_ref"] for d in env["decisions"]} == kept and set(verdict["facts"]) == kept
    assert not any(a["slot"] in held for a in env["context"]["line_annotations"])
    ids = {p["id"] for p in env["context"]["passages"]}
    assert all(a["passage_id"] in ids for a in env["context"]["line_annotations"])
    assert not any(ref in json.dumps(env) for ref in held)
    _withheld_everywhere(reply, "USD 9000", "USD 500")
    # the envelope as sent passes the shared checks on its own, and gives each kept figure the verdict the reply states
    again = decision_adapter.present(env, facts.approved_verifier())
    assert again.withheld_all is None and set(again.verdicts) == kept
    for ref in kept:                                            # exactly the verdict the whole response gave each kept figure
        w, v = again.verdicts[ref], whole[ref]
        assert (w.presentable, w.value, tuple(w.reasons), w.decision["resolution_version"]) == \
            (v.presentable, v.value, tuple(v.reasons), v.decision["resolution_version"])
        assert verdict["facts"][ref]["resolution_version"] == v.decision["resolution_version"]
    assert any(again.verdicts[ref].presentable for ref in kept)
    shown = {f["slot"]: f["value"] for f in reply["contract_facts"]["facts"] if f["presentable"]}
    assert shown["TERMINATION NOTICE"] == "90 days" and shown["LIABILITY CAP"] == "USD 120400"


def test_two_figures_of_one_name_from_two_contracts_are_told_apart_by_their_contract_in_the_coverage_and_the_text(world, monkeypatch):
    fx, reply = _mixed(world, monkeypatch)
    text, cov = reply["text"], reply["coverage"]
    assert {w["slot"] for w in cov["withheld"]} == {f"MONTHLY FEE ({CORBEL_OF})", f"LATE FEE ({CORBEL_OF})"}
    assert f"MONTHLY FEE ({MSA_OF})" in {s["slot"] for s in cov["shown_despite"]}
    assert f"MONTHLY FEE ({CORBEL_OF}): withheld as of " in text
    assert f"MONTHLY FEE ({MSA_OF}) is shown although Corbel Media could not be read" in text
    assert "\nMONTHLY FEE:" not in text and "\nMONTHLY FEE is shown" not in text      # never the bare name of two figures


def test_a_cut_down_response_that_does_not_check_out_as_the_whole_one_did_carries_no_envelope(world, monkeypatch):
    """Fail closed: when the shared checks over the cut-down response differ from the whole one's for any kept figure, the reply has no
    envelope, so no screen shows a kept figure as current; its text states the kept figures from the whole response, as before."""
    from dataclasses import replace

    from agentic_os.knowledge import facts
    real = facts.present_again

    def differs(res, cut):
        p = real(res, cut)
        ref = next(iter(p.verdicts))
        p.verdicts[ref] = replace(p.verdicts[ref], reasons=("changed",) + tuple(p.verdicts[ref].reasons))
        return p
    monkeypatch.setattr(facts, "present_again", differs)
    _fx, reply = _mixed(world, monkeypatch)
    assert reply["resolution"] is None and reply["verdict"]["withheld_all"] is None and reply["coverage"]["withheld"]
    assert not {w["fact_ref"] for w in reply["coverage"]["withheld"]} & set(reply["verdict"]["facts"])
    assert f"LIABILITY CAP ({MSA_OF}): in force as of " in reply["text"]
    _withheld_everywhere(reply, "USD 9000", "USD 500")


def test_a_contract_is_named_only_in_words_a_screen_shows(tmp_path, monkeypatch):
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    scope = coverage.Scope(readable=[(None, "main", "a", "Documents")], project="main")

    def words(docs):
        return coverage.contract_words(_fact(), coverage._Readings(_Indexer({"a": _FI("r-a", docs)}), scope))
    assert words(DUNMORE) == "MSA, Dunmore Retail plc and Ivel Freight Ltd"
    assert words([("B0.txt", "base", "Agreement No. 2", ("Dunmore Retail plc", "Ivel Freight Ltd"))]) == \
        "the contract of Dunmore Retail plc and Ivel Freight Ltd"                  # a title with a number in it is never shown
    assert words([("B0.txt", "base", "MSA", ("Fund 7 LP",))]) == "MSA"
    assert words([("B0.txt", "base", "", ())]) == ""
    j = coverage.Judgement(contracts={"r": ""})
    assert j.named("r", "MONTHLY FEE") == "MONTHLY FEE"


def test_figures_whose_contracts_read_the_same_are_told_apart_by_their_folder(tmp_path, monkeypatch):
    """Review Major 3: two statements of work between the same parties, whose titles carry a number, read "the contract of A and B"."""
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    sow = lambda n: [(f"S{n}.txt", "base", f"Statement of Work No. {n}", ("Dunmore Retail plc", "Ivel Freight Ltd"))]   # noqa: E731
    idx = _Indexer({"a": _FI("r-a", sow(1)), "b": _FI("r-b", sow(2))})
    scope = coverage.Scope(readable=[(None, "main", "a", "Alpha (this session only)"), (None, "main", "b", "Beta (this session only)")],
                           project="main")
    one, two = _fact("r-a", "S1.txt"), _fact("r-b", "S2.txt")
    two.slot = SimpleNamespace(ref="fam:y#slot:monthly fee", label="Monthly Fee")
    part = coverage.Part("error", "", "", "", "error", "x")
    j = coverage.judge([one, two], [part], idx, scope)
    assert j.named(one.slot.ref, "Monthly Fee") == "Monthly Fee (the contract of Dunmore Retail plc and Ivel Freight Ltd, in Alpha)"
    assert j.named(two.slot.ref, "Monthly Fee") == "Monthly Fee (the contract of Dunmore Retail plc and Ivel Freight Ltd, in Beta)"


def test_a_cut_down_response_never_carries_anything_of_a_withheld_figure_whatever_the_producer_sent(world, monkeypatch):
    """Review Major 2: a kept decision that carries an entry naming a withheld figure (present() would drop it as unbound, so the kept
    verdict does not change) makes the cut fail closed: no envelope."""
    from agentic_os.knowledge import decision_adapter, facts, facts_render
    real = facts_render.kept_response
    seen = {}

    def planted(resolution, presented, withheld):
        ref = next(iter(withheld))
        for d in resolution.envelope["decisions"]:
            if d["fact_ref"] not in withheld:
                d.setdefault("history", []).append({"fact_ref": ref, "kind": "history", "ref": "x", "resolution_version": "y"})
                break
        # the shared checks would see nothing wrong (the kept verdicts as they were): only the residue check stands in the way
        monkeypatch.setattr(facts, "present_again", lambda res, cut: decision_adapter.Presented(
            None, {k: v for k, v in presented.verdicts.items() if k not in withheld}, cut))
        seen["cut"] = real(resolution, presented, withheld)
        return seen["cut"]
    monkeypatch.setattr(facts_render, "kept_response", planted)
    _fx, reply = _mixed(world, monkeypatch)
    assert seen["cut"] is None and reply["resolution"] is None and reply["coverage"]["withheld"]
    _withheld_everywhere(reply, "USD 9000", "USD 500")


def test_a_cut_down_response_that_cannot_be_checked_again_carries_no_envelope_and_no_error(world, monkeypatch):
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "present_again", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("approvals store gone")))
    _fx, reply = _mixed(world, monkeypatch)
    assert reply["resolution"] is None and reply["coverage"]["withheld"] and "text" in reply


def test_figures_whose_contracts_and_folders_read_the_same_get_a_letter_each_in_signing_order(tmp_path, monkeypatch):
    """Review r2 M1: two statements of work between the same parties in one folder."""
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    docs = [("S1.txt", "base", "Statement of Work No. 1", ("Ivel Freight Ltd", "Dunmore Retail plc")),
            ("S2.txt", "base", "Statement of Work No. 2", ("Dunmore Retail plc", "Ivel Freight Ltd"))]
    idx = _Indexer({"a": _FI("r-a", docs)})
    scope = coverage.Scope(readable=[(None, "main", "a", "Ivel")], project="main")
    later, earlier = _fact("r-a", "S2.txt"), _fact("r-a", "S1.txt")
    later.evidence[0].signed, earlier.evidence[0].signed = "2024-03-01", "2023-01-15"
    earlier.slot = SimpleNamespace(ref="fam:y#slot:monthly fee", label="Monthly Fee")
    j = coverage.judge([later, earlier], [coverage.Part("error", "", "", "", "error", "x")], idx, scope)
    both = "the contract of Dunmore Retail plc and Ivel Freight Ltd"       # parties in one order, whatever order a document names them
    assert j.named(earlier.slot.ref, "Monthly Fee") == f"Monthly Fee ({both}, contract A)"
    assert j.named(later.slot.ref, "Monthly Fee") == f"Monthly Fee ({both}, contract B)"


def test_a_cut_drops_every_passage_of_a_withheld_figures_document_and_refuses_any_trace_of_its_evidence(world, monkeypatch):
    """Review r2 m3: a passage of the withheld figure's document that no line annotation names is dropped too; and a kept decision that
    carries the withheld figure's evidence ref under another fact ref makes the cut fail closed."""
    from agentic_os.knowledge import decision_adapter, facts, facts_render
    real = facts_render.kept_response
    seen = {}

    def extra_passage(resolution, presented, withheld):
        ctx = resolution.envelope["context"]
        fw = next(f for f in ctx["facts"] if decision_adapter.slot_ref_of(f) in withheld)
        ev = fw["evidence"][0]
        ctx["passages"].append({"id": "p-unannotated", "scope": ev["scope"], "source_id": ev["source_id"],
                                "source_version": ev["source_version"], "span": {"locator": "span-unannotated", "quote_hash": ev["span"]["quote_hash"]}})
        seen["hash"] = ev["span"]["quote_hash"]
        seen["cut"] = real(resolution, presented, withheld)
        return seen["cut"]
    monkeypatch.setattr(facts_render, "kept_response", extra_passage)
    _fx, reply = _mixed(world, monkeypatch)
    assert seen["cut"] is not None and reply["resolution"] is not None
    assert "p-unannotated" not in json.dumps(reply["resolution"]) and seen["hash"] not in json.dumps(reply)

    def planted_ref(resolution, presented, withheld):
        ctx = resolution.envelope["context"]
        fw = next(f for f in ctx["facts"] if decision_adapter.slot_ref_of(f) in withheld)
        for d in resolution.envelope["decisions"]:
            if d["fact_ref"] not in withheld:
                d.setdefault("history", []).append({"fact_ref": "fam:other#slot:x", "kind": "history", "ref": fw["evidence"][0]["ref"],
                                                    "resolution_version": "y"})
                break
        monkeypatch.setattr(facts, "present_again", lambda res, cut: decision_adapter.Presented(
            None, {k: v for k, v in presented.verdicts.items() if k not in withheld}, cut))
        seen["cut2"] = real(resolution, presented, withheld)
        return seen["cut2"]
    monkeypatch.setattr(facts_render, "kept_response", planted_ref)
    _fx, reply = _mixed(world, monkeypatch)
    assert seen["cut2"] is None and reply["resolution"] is None


def test_one_contract_gets_one_letter_for_every_figure_of_it(tmp_path, monkeypatch):
    """Review r3 M1: the letter belongs to the contract, not to each group of same-named figures."""
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    docs = [("S1.txt", "base", "Statement of Work No. 1", ("Dunmore Retail plc", "Ivel Freight Ltd")),
            ("S2.txt", "base", "Statement of Work No. 2", ("Dunmore Retail plc", "Ivel Freight Ltd")),
            ("A9.txt", "amendment", "Amendment", ("Dunmore Retail plc", "Ivel Freight Ltd"))]
    idx = _Indexer({"a": _FI("r-a", docs)})
    scope = coverage.Scope(readable=[(None, "main", "a", "Ivel (this session only)")], project="main")

    def fig(fam, label, path, signed):
        f = _fact("r-a", path)
        f.slot = SimpleNamespace(ref=f"{fam}#slot:{label.lower()}", label=label)
        f.evidence[0].signed = signed
        return f
    figs = [fig("fam:one", "Monthly Fee", "S1.txt", "2023-01-15"), fig("fam:one", "Late Fee", "A9.txt", "2025-06-01"),
            fig("fam:two", "Monthly Fee", "S2.txt", "2024-03-01"), fig("fam:two", "Late Fee", "S2.txt", "2024-03-01"),
            fig("fam:one", "Termination Notice", "S1.txt", "2023-01-15")]
    j = coverage.judge(figs, [coverage.Part("error", "", "", "", "error", "x")], idx, scope)
    one = {j.contracts[f.slot.ref] for f in figs if f.slot.ref.startswith("fam:one")}
    two = {j.contracts[f.slot.ref] for f in figs if f.slot.ref.startswith("fam:two")}
    assert one == {"the contract of Dunmore Retail plc and Ivel Freight Ltd, contract A"}
    assert two == {"the contract of Dunmore Retail plc and Ivel Freight Ltd, contract B"}
    assert j.named("fam:one#slot:x", "ONE-OFF FEE") == "ONE-OFF FEE"            # no contract known for it: the name alone
    j.contracts["fam:one#slot:one-off fee"] = "MSA, Acme Ltd and Fenwick plc"
    assert j.named("fam:one#slot:one-off fee", "ONE-OFF FEE") == "ONE-OFF FEE (MSA, Acme Ltd and Fenwick plc)"


def _stub_present_again(monkeypatch, presented, withheld):
    """The shared re-check stands aside (the kept verdicts as they were): only the guard a test plants for is left to refuse the cut."""
    from agentic_os.knowledge import decision_adapter, facts
    monkeypatch.setattr(facts, "present_again", lambda res, cut: decision_adapter.Presented(
        None, {k: v for k, v in presented.verdicts.items() if k not in withheld}, cut))


def _with_cut(monkeypatch, plant):
    from agentic_os.knowledge import facts_render
    real, seen = facts_render.kept_response, {}

    def wrapped(resolution, presented, withheld):
        plant(resolution.envelope, withheld)
        _stub_present_again(monkeypatch, presented, withheld)
        seen["cut"] = real(resolution, presented, withheld)
        return seen["cut"]
    monkeypatch.setattr(facts_render, "kept_response", wrapped)
    return seen


def _withheld_fact(env, withheld):
    from agentic_os.knowledge import decision_adapter
    return next(f for f in env["context"]["facts"] if decision_adapter.slot_ref_of(f) in withheld)


def test_only_the_bound_entries_check_refuses_a_kept_decision_entry_of_another_resolution(world, monkeypatch):
    def plant(env, withheld):
        d = next(d for d in env["decisions"] if d["fact_ref"] not in withheld and d.get("citations"))
        d["citations"].append({**d["citations"][0], "resolution_version": "0" * 64})    # its own figure, another resolution: no trace
    seen = _with_cut(monkeypatch, plant)
    _fx, reply = _mixed(world, monkeypatch)
    assert seen["cut"] is None and reply["resolution"] is None


def test_only_the_residue_check_refuses_a_withheld_clause_copied_into_a_kept_decision(world, monkeypatch):
    def plant(env, withheld):
        text = _withheld_fact(env, withheld)["evidence"][0]["text"]["text"]
        d = next(d for d in env["decisions"] if d["fact_ref"] not in withheld)
        d["inputs"] = {**(d.get("inputs") or {}), "note": text}                      # bound entries only; the clause under another member
    seen = _with_cut(monkeypatch, plant)
    _fx, reply = _mixed(world, monkeypatch)
    assert seen["cut"] is None and reply["resolution"] is None


def test_a_withheld_value_that_reads_like_a_date_or_status_word_of_the_cut_does_not_refuse_it(world, monkeypatch):
    def plant(env, withheld):
        ev = _withheld_fact(env, withheld)["evidence"][0]
        ev.setdefault("value", {})
        if isinstance(ev["value"], dict):
            ev["value"]["raw"] = env["context"]["as_of"]
        ev["text"] = {**(ev.get("text") or {}), "text": "deleted"}
        kept = next(d for d in env["decisions"] if d["fact_ref"] not in withheld and d.get("citations"))
        kept["citations"][0]["label"] = "deleted"                                     # a status word of a kept entry equal to it
    seen = _with_cut(monkeypatch, plant)
    _fx, reply = _mixed(world, monkeypatch)
    assert seen["cut"] is not None and reply["resolution"] is not None


def test_contract_words_too_long_with_a_letter_give_the_letter_alone(tmp_path, monkeypatch):
    """Review r4 M1: words of 149-160 characters plus ", contract A" are too long; the letter alone still tells the contracts apart."""
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    four = ("Dunmore Retail Holdings International plc", "Ivel Freight Logistics Services Ltd", "Corbel Media Group Holdings Ltd", "Fenwick Tools plc")
    docs = [("S1.txt", "base", "Statement of Work No. 1", four), ("S2.txt", "base", "Statement of Work No. 2", four)]
    idx = _Indexer({"a": _FI("r-a", docs)})
    scope = coverage.Scope(readable=[(None, "main", "a", "Ivel")], project="main")
    one, two = _fact("r-a", "S1.txt"), _fact("r-a", "S2.txt")
    one.evidence[0].signed, two.evidence[0].signed = "2023-01-15", ""
    two.slot = SimpleNamespace(ref="fam:y#slot:monthly fee", label="Monthly Fee")
    j = coverage.judge([two, one], [coverage.Part("error", "", "", "", "error", "x")], idx, scope)
    assert 149 <= len(coverage.contract_words(one, coverage._Readings(idx, scope))) <= 160
    assert j.named(one.slot.ref, "Monthly Fee") == "Monthly Fee (contract A)"     # signed first
    assert j.named(two.slot.ref, "Monthly Fee") == "Monthly Fee (contract B)"     # no signing date: last


def test_the_document_that_names_a_contract_does_not_depend_on_the_order_of_its_figures(tmp_path, monkeypatch):
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    docs = [("B0.txt", "base", "Master Services Agreement", ("Dunmore Retail plc", "Ivel Freight Ltd")),
            ("R1.txt", "restatement", "Amended and Restated Agreement", ("Dunmore Retail plc", "Ivel Freight Ltd"))]
    readings = coverage._Readings(_Indexer({"a": _FI("r-a", docs)}), coverage.Scope(readable=[(None, "main", "a", "Docs")], project="main"))
    a, b = _fact("r-a", "B0.txt"), _fact("r-a", "R1.txt")
    assert coverage.contract_words([a, b], readings) == coverage.contract_words([b, a], readings) == \
        "Amended and Restated Agreement, Dunmore Retail plc and Ivel Freight Ltd"    # the restatement, whichever comes first


def test_two_groups_of_contracts_that_read_the_same_never_share_a_letter(tmp_path, monkeypatch):
    """Review r5 M-1: letters run across the whole answer."""
    from agentic_os.knowledge import facts
    monkeypatch.setattr(facts, "evidence_span", lambda e: (e.span.locator, 0, 1))
    p1, p2 = ("Dunmore Retail plc", "Ivel Freight Ltd"), ("Corbel Media Ltd", "Fenwick Tools plc")
    docs = [(f"S{n}.txt", "base", f"Statement of Work No. {n}", p1 if n < 3 else p2) for n in range(1, 5)]
    idx = _Indexer({"a": _FI("r-a", docs)})
    scope = coverage.Scope(readable=[(None, "main", "a", "Docs")], project="main")
    figs = []
    for n in range(1, 5):
        f = _fact("r-a", f"S{n}.txt")
        f.slot = SimpleNamespace(ref=f"fam:{n}#slot:monthly fee", label="Monthly Fee")
        f.evidence[0].signed = f"202{n}-01-01"
        figs.append(f)
    j = coverage.judge(figs, [coverage.Part("error", "", "", "", "error", "x")], idx, scope)
    letters = [j.contracts[f.slot.ref].rsplit("contract ", 1)[-1] for f in figs]
    assert sorted(letters) == ["A", "B", "C", "D"]
