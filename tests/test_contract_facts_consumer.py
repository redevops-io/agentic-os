"""agentic-os as a CONSUMER of Context Runtime's contract facts (phase P3a of the amendment architecture).

What is pinned here:

* ownership: Context Runtime is the only place facts are extracted and resolved; agentic-os imports its public API in one module
  (agentic_os/knowledge/facts.py) and holds no extractor, vocabulary, status, precedence or chain rule of its own;
* one structured contract: Sidekick with a model, Sidekick's closest passages and ``knowledge.search`` for connected agents all render the
  runtime-contracts ``ResolvedContext`` that ``facts.resolve`` returned, through ``facts_render.render``; a consumer that bypassed them
  would show lines without statuses, and the bypass tests fail then;
* every status (in force, superseded, deleted, conditional, conflicted, unresolved, not stated, incomplete), end to end, through each
  consumer;
* the lifecycle: incremental re-indexing, a new version of a file, a deleted file, Remove (revocation), an agent's authorization and
  the cached reader-scope snapshot; answers change on the next question and snapshot ids change;
* restatements inherit the slot's status; a cross-folder amendment counts only for a reader of both folders;
* document answers are off unless AGENTIC_OS_DOCUMENT_ANSWERS is set;
* the question path never scans the corpus (no ``scan_units`` / ``scan_as_person``, no extraction per question).
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from tests._desktop_world import DesktopWorld
from tests.test_model_egress import Capture

ROOT = Path(__file__).resolve().parents[1]
pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")

# ── documents: one contract family per folder, each status produced by Context Runtime's own rules ─────────────────────────────────────
MSA = """MASTER SERVICES AGREEMENT between Dunmore Retail plc ("Supplier") and Ivel Freight Ltd ("Customer"), made on 2022-10-16.

1. Definitions

1.1 "Cure Period" means 120 days.

5.1 WARRANTY PERIOD: Supplier warrants the Services for 6 months after delivery.

3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 47200 each month.

6.1 TERMINATION NOTICE: Either party may terminate for convenience on 90 days written notice.

3.3 LATE FEE: Customer shall pay a Late Fee of USD 118400 for each overdue invoice.

4.1 LIABILITY CAP: Each party's cumulative exposure is capped at USD 120400.
"""
A1 = """AMENDMENT NO. 1 between Dunmore Retail plc and Ivel Freight Ltd, dated 2022-12-24; the changes below apply from the date of signature.

WHEREAS the parties are bound by the Master Services Agreement made on 2022-10-16 and now agree as follows.

1. The Monthly Fee is amended to read USD 16400 in the Agreement.

2. The Late Fee is deleted in its entirety.

3. Subject to the Customer's written consent notice, the Warranty Period is amended to read 12 months in the Agreement.

Except as expressly modified by this instrument, all terms remain in full force.
"""


def _amendment(n: int, date: str, body: str) -> str:
    return (f"AMENDMENT NO. {n} between Dunmore Retail plc and Ivel Freight Ltd, dated {date}; the changes below apply from the date of signature.\n\n"
            "WHEREAS the parties are bound by the Master Services Agreement made on 2022-10-16 and now agree as follows.\n\n"
            f"1. {body}\n\nExcept as expressly modified by this instrument, all terms remain in full force.\n")


A2 = _amendment(2, "2023-02-15", "The Termination Notice is amended to read 60 days in the Agreement.")
A3 = _amendment(3, "2023-02-15", "The Termination Notice is amended to read 30 days in the Agreement.")
FAMILY = {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1, "A2_Amendment_No_2.txt": A2, "A3_Amendment_No_3.txt": A3}

AMBIGUOUS = {
    "B0_Agreement.txt": 'MASTER SERVICES AGREEMENT between Harrow Systems Ltd ("Supplier") and Mill Lane Bakery Ltd ("Customer"), made on 2022-03-01.\n\n'
                        "7.1 NOTICE PERIOD: Customer may end a service on 30 days notice.\n\n7.2 NOTICE PERIOD: Supplier may end a service on 90 days notice.\n",
    "A1_Amendment.txt": "AMENDMENT NO. 1 between Harrow Systems Ltd and Mill Lane Bakery Ltd, dated 2022-09-01; the changes below apply from the date of signature.\n\n"
                        "WHEREAS the parties are bound by the Master Services Agreement made on 2022-03-01 and now agree as follows.\n\n"
                        "1. The Notice Period is amended to read 45 days in the Agreement.\n",
}
CORBEL = 'MASTER SERVICES AGREEMENT between Corbel Media Ltd ("Supplier") and Fenwick Tools plc ("Customer"), made on 2021-05-04.\n\n' \
         "3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 9000 each month.\n\n3.3 LATE FEE: Customer shall pay a Late Fee of USD 500 for each overdue invoice.\n"
RESTATED = {
    "B0.txt": CORBEL,
    "A1.txt": 'AMENDED AND RESTATED MASTER SERVICES AGREEMENT between Corbel Media Ltd ("Supplier") and Fenwick Tools plc ("Customer"), dated 2022-05-04; '
              "the changes below apply from the date of signature.\n\nThis Agreement amends, restates and supersedes the Master Services Agreement made on 2021-05-04.\n\n"
              "1. Definitions\n\n3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 9900 each month.\n",
}
PARTIAL = {
    "B0.txt": CORBEL,
    "A1.txt": "AMENDMENT NO. 1 between Corbel Media Ltd and Fenwick Tools plc, dated 2022-01-10; the changes below apply from the date of signature.\n\n"
              "WHEREAS the parties are bound by the Master Services Agreement made on 2021-05-04 and now agree as follows.\n\n"
              "1. The Monthly Fee is amended as set out in Schedule 9 for some of the services.\n",
}

Q_ALL = "What Monthly Fee, Late Fee, Warranty Period and Termination Notice apply under the Master Services Agreement?"


@pytest.fixture
def w(tmp_path, monkeypatch):
    from agentic_os.knowledge import facts
    facts.forget_readers()
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def ask(w, text):
    return w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": text}).json()


def facts_of(reply) -> dict:
    """slot label (case-folded) -> structured fact, from the reply's ``contract_facts`` record (the same record knowledge.search returns)."""
    return {f["slot"].casefold(): f for f in (reply.get("contract_facts") or {}).get("facts") or []}


def line_statuses(citations) -> list:
    """(line text, [statuses]) of every quoted line of every citation."""
    out = []
    for c in citations:
        st = {x["line"]: [s["status"] for s in x["statuses"]] for x in c.get("line_status") or []}
        if c.get("added_by_app"):
            out.append((c["passage"], st.get("", [])))
            continue
        parts = [p for p in re.split(r"\n[ \t]*\n", c["passage"]) if p.strip() and p.strip() != "[...]"]
        for lid, text in zip(c.get("lines") or [], parts):
            out.append((text, st.get(lid, [])))
    return out


def status_of_line(citations, needle: str) -> list:
    hits = [s for t, s in line_statuses(citations) if needle in t]
    assert hits, f"{needle!r} is not quoted"
    return hits[0]


def agent_view(w):
    agent = w.connect_agent(["projects.read", "knowledge.read"])
    assert w.allow(agent).status_code == 200
    return agent


def agent_search(agent, query) -> dict:
    out = agent.invoke("knowledge.search", query=query)
    assert out["status"] == "ok", out
    return out["output"]


# ── ownership: Context Runtime resolves, agentic-os consumes ──────────────────────────────────────────────────────────────────────────
ALLOWED_CR = {"ContractIndexer", "Document", "PassageRef", "ReaderScopeResolver", "RegistrationFacts"}


def _py_files():
    return [p for p in (ROOT / "agentic_os").rglob("*.py") if "projects_ui" not in p.parts]


def test_only_facts_py_imports_context_runtime_and_only_its_public_contract_api():
    importers = {}
    for p in _py_files():
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
            for m in mods:
                if m == "context_runtime" or m.startswith(("context_runtime.contracts", "context_runtime.context_planning")):
                    importers.setdefault(str(p.relative_to(ROOT)), set()).add(m)
    # (agentic_os/app_gate.py and tool_actions.py import Context Runtime's tool and console integrations, which are not contract facts)
    # (the bare package: only its version string, bound into a person's confirmation as the verifier version)
    assert importers == {"agentic_os/knowledge/facts.py": {"context_runtime", "context_runtime.contracts"}}, importers
    # and only names of the package's public API, through its top-level module (no resolver, linker, scope or extractor internals)
    src = (ROOT / "agentic_os/knowledge/facts.py").read_text(encoding="utf-8")
    used = set(re.findall(r"\bC\.([A-Za-z_]+)", src))
    assert used and used <= ALLOWED_CR, used - ALLOWED_CR
    import context_runtime.contracts as C
    assert all(n in C.__all__ for n in ALLOWED_CR)


def test_agentic_os_holds_no_extractor_vocabulary_or_resolution_rule():
    """No relation vocabulary, change forms, status or precedence logic, chain arithmetic or per-question scan in the app."""
    forbidden = [r"x-contracts\.", r"CHANGE_FORMS", r"\bresolve_events\b", r"\blink_scope\b", r"\bverify_linked\b", r"\bextract_document\b",
                 r"later_effective", r"precedence_clause", r"amendment_guard", r"\bscan_units\b", r"\bscan_as_person\b", r"def analyse\b",
                 r"is amended to read", r"restates and supersedes", r"FactStatus\(", r"from runtime_contracts\.graph\.resolved import",
                 ]
    # activation and completeness belong to Context Runtime / runtime-contracts (owner directive 2026-12-06): none of it in the document-answer path
    in_answer_path = [r"\bItemStatus\b", r"\.activate\(", r"\bCoverageStatus\b", r"\bCompleteness\(", r"compute_snapshot_id", r"\bCoverageRecord\(",
                      r"\.complete\s*=", r"VerificationState\(", r"ExtractorKind\("]
    answer_path = lambda p: "knowledge" in p.parts or "agent_gateway" in p.parts or p.name in ("projects_api.py", "sources_rag.py")   # noqa: E731
    hits = []
    for p in _py_files():
        text = p.read_text(encoding="utf-8")
        for pat in forbidden + (in_answer_path if answer_path(p) else []):
            if re.search(pat, text):
                hits.append(f"{p.relative_to(ROOT)}: {pat}")
    assert not hits, hits
    # the renderer reads statuses from the ResolvedContext objects only; it never parses a status out of text
    render_src = (ROOT / "agentic_os/knowledge/facts_render.py").read_text(encoding="utf-8")
    regexes = re.findall(r"re\.(?:compile|search|match|findall|finditer|sub|split)\(([^)]*)\)", render_src)
    assert regexes == ['r"[^\\W\\d_]+"'], regexes                  # one word tokenizer (ordering of added clauses), nothing that reads a status


def test_the_question_path_never_extracts_or_scans_the_corpus(w, monkeypatch):
    """Extraction runs at indexing only: a question with the folder already indexed calls no extractor, and Context Runtime links the reader
    scope once (the cached ReaderScopeResolver), not per question."""
    import context_runtime.contracts.index as idx
    from agentic_os.knowledge import facts
    w.register(w.folder("contracts", FAMILY))
    calls = {"build": 0}
    real = idx.ContractIndexer.build

    def counting(self, docs):
        calls["build"] += 1
        return real(self, docs)
    monkeypatch.setattr(idx.ContractIndexer, "build", counting)
    first = ask(w, Q_ALL)
    assert facts_of(first)["monthly fee"]["status"] == "in_force"
    relinks = [r.resolver.relinks for r in facts._READERS.values()]
    for _ in range(3):
        ask(w, Q_ALL)
    assert calls["build"] == 0
    assert [r.resolver.relinks for r in facts._READERS.values()] == relinks


# ── every consumer goes through facts.resolve and facts_render.render ──────────────────────────────────────────────────────────────────
def _model_world(tmp_path, monkeypatch, answer='{"lines": []}'):
    c = Capture(answer=answer)
    w = DesktopWorld(tmp_path, monkeypatch, apps=True, env={"SIDEKICK_MODEL_BASE_URL": c.url})
    w.post("/api/model-egress", {"url": c.url, "categories": ["question", "knowledge"]})
    return w, c


@pytest.mark.parametrize("consumer", ["closest", "model", "agent"])
def test_no_consumer_bypasses_the_resolved_context(tmp_path, monkeypatch, consumer):
    """When resolution is unavailable every consumer withholds the document lines (fail closed), and when it is available every consumer's
    quoted lines are exactly what ``facts_render.render`` produced from the ``ResolvedContext``."""
    from agentic_os.knowledge import facts, facts_render
    facts.forget_readers()
    c = None
    if consumer == "model":
        w, c = _model_world(tmp_path, monkeypatch, '{"lines": ["1.1", "1.2", "1.3"]}')
    else:
        w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    try:
        w.register(w.folder("contracts", FAMILY))
        agent = agent_view(w) if consumer == "agent" else None
        rendered = []
        real_render = facts_render.render

        def spy(*a, **kw):
            out = real_render(*a, **kw)
            rendered.append(out)
            return out
        monkeypatch.setattr(facts_render, "render", spy)

        def run():
            if agent is not None:
                return agent_search(agent, Q_ALL)
            return ask(w, Q_ALL)
        r = run()
        cites = r["passages"] if agent is not None else r["citations"]
        assert cites and rendered and cites == rendered[-1].citations
        assert (r.get("resolved_context") or {}).get("schema") == "aos.resolved-context/v1"
        # resolution unavailable: nothing of the documents is shown, by any consumer
        def boom(*a, **kw):
            raise facts.FactsUnavailable("error")
        monkeypatch.setattr(facts, "resolve", boom)
        r = run()
        cites = r["passages"] if agent is not None else r["citations"]
        assert cites == [] and "47200" not in json.dumps(r) and "16400" not in json.dumps(r)
        if consumer == "model":
            n = len(c.completions)
            ask(w, Q_ALL)
            assert len(c.completions) == n                     # withheld before any model call
    finally:
        if c is not None:
            c.close()


# ── every status, through every consumer ──────────────────────────────────────────────────────────────────────────────────────────
CASES = [
    # (folder files, question, slot, status, value shown as current or None, a line that states it, that line's status)
    (FAMILY, Q_ALL, "monthly fee", "in_force", "USD 16400", "USD 16400", "in_force"),
    (FAMILY, Q_ALL, "monthly fee", "in_force", "USD 16400", "USD 47200", "superseded"),
    (FAMILY, Q_ALL, "late fee", "deleted", "deleted", "Late Fee is deleted", "deleted"),
    (FAMILY, Q_ALL, "warranty period", "conditional", None, "12 months", "conditional"),
    (FAMILY, Q_ALL, "termination notice", "conflicted", None, "60 days", "conflicted"),
    (AMBIGUOUS, "What Notice Period applies under the Master Services Agreement?", "notice period", "unresolved", None, "45 days", "unresolved"),
    (RESTATED, "What Late Fee and Monthly Fee apply under the Master Services Agreement?", "late fee", "not_stated", None, "USD 500", "not_stated"),
    (PARTIAL, "What Monthly Fee applies under the Master Services Agreement?", "monthly fee", "incomplete", None, None, None),
]


def _check_reply(facts_map, cites, slot, status, value, needle, line_status):
    f = facts_map[slot]
    assert f["status"] == status, (slot, f)
    if status in ("in_force", "deleted"):
        assert f["may_present_value_as_current"] is True and f["value"] == value
    else:
        assert f["value"] is None and f["may_present_value_as_current"] is False
    if needle is not None:
        assert line_status in status_of_line(cites, needle)
    if status == "incomplete":
        assert "USD 9000" not in json.dumps(cites)                 # the only status that withholds lines


@pytest.mark.parametrize("files,question,slot,status,value,needle,line_status", CASES)
def test_each_status_through_sidekick_closest_passages(w, files, question, slot, status, value, needle, line_status):
    w.register(w.folder("docs", files))
    r = ask(w, question)
    _check_reply(facts_of(r), r["citations"], slot, status, value, needle, line_status)
    if status == "in_force":
        assert f"in force as of {r['contract_facts']['as_of']}: {value}" in r["text"]


@pytest.mark.parametrize("files,question,slot,status,value,needle,line_status", CASES)
def test_each_status_through_knowledge_search(w, files, question, slot, status, value, needle, line_status):
    w.register(w.folder("docs", files))
    out = agent_search(agent_view(w), question)
    _check_reply(facts_of(out), out["passages"], slot, status, value, needle, line_status)
    if status != "not_stated":                                      # a slot with no statement gets no sentence of its own
        assert any(slot in s.casefold() for s in out["facts"])


@pytest.mark.parametrize("files,question,slot,status,value,needle,line_status", CASES)
def test_each_status_through_sidekick_with_a_model_whatever_it_chooses(tmp_path, monkeypatch, files, question, slot, status, value, needle, line_status):
    """The model chooses every offered line, then only the first one: the statuses are the ResolvedContext's either way (the model cannot override them)."""
    from agentic_os.knowledge import facts
    facts.forget_readers()
    w, c = _model_world(tmp_path, monkeypatch)
    try:
        w.register(w.folder("docs", files))
        closest = ask(w, question)                                   # the model's answer is not a choice here: the closest passages, the same lines
        ids = [i for cit in closest["citations"] if not cit.get("added_by_app") for i in cit["lines"]]
        if status == "incomplete":
            assert closest.get("contract_facts_withheld") or "USD 9000" not in json.dumps(closest["citations"])
            return
        for chosen in (ids[:6], ids[:1]):
            c.answer = json.dumps({"lines": chosen})
            r = ask(w, question)
            assert r["model_selected"] is True, r.get("model_answer_withheld")
            fm = facts_of(r)
            assert fm[slot]["status"] == status and (fm[slot]["value"] == value if value else fm[slot]["value"] is None)
            if needle is not None and any(needle in t for t, _s in line_statuses(r["citations"])):
                assert line_status in status_of_line(r["citations"], needle)
    finally:
        c.close()


def test_a_chosen_superseded_line_is_marked_and_the_controlling_clause_added(tmp_path, monkeypatch):
    """The model picks only the base clause that a later amendment replaced: the app labels it superseded, adds the amendment's clause beside it and
    says the value in force; nothing presents USD 47200 as current."""
    from agentic_os.knowledge import facts
    facts.forget_readers()
    w, c = _model_world(tmp_path, monkeypatch)
    try:
        w.register(w.folder("docs", FAMILY))
        closest = ask(w, "What Monthly Fee applies?")
        target = None
        for cit in closest["citations"]:
            parts = [p for p in re.split(r"\n[ \t]*\n", cit["passage"]) if p.strip() and p.strip() != "[...]"]
            for lid, text in zip(cit.get("lines") or [], parts):
                if "USD 47200" in text:
                    target = lid
        assert target
        c.answer = json.dumps({"lines": [target]})
        r = ask(w, "What Monthly Fee applies?")
        assert r["model_selected"] is True
        assert "superseded" in status_of_line(r["citations"], "USD 47200")
        added = [x for x in r["citations"] if x.get("added_by_app")]
        assert any("USD 16400" in x["passage"] and x["why"] == "controlling" for x in added)
        assert r["contract_facts"]["status_override_prevented"] >= 1 and r["contract_facts"]["added_locators"] == [x["locator"] for x in added]
        assert "MONTHLY FEE: in force as of" in r["text"] and "USD 16400" in r["text"]
    finally:
        c.close()


def test_restatements_inherit_the_slot_status_in_every_consumer(w):
    """An order form that restates the base figure (and says it restates it) is evidence of the same slot: once an amendment changes the slot, the
    order form's line is superseded too, wherever it is written."""
    order_form = ('AMENDED AND RESTATED MASTER SERVICES AGREEMENT between Corbel Media Ltd ("Supplier") and Fenwick Tools plc ("Customer"), dated 2021-06-01; '
                  "the changes below apply from the date of signature.\n\nThis Agreement amends, restates and supersedes the Master Services Agreement made on "
                  "2021-05-04.\n\n1. Definitions\n\n3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 9000 each month.\n\n"
                  "3.3 LATE FEE: Customer shall pay a Late Fee of USD 500 for each overdue invoice.\n")
    amend = ("AMENDMENT NO. 1 between Corbel Media Ltd and Fenwick Tools plc, dated 2022-01-10; the changes below apply from the date of signature.\n\n"
             "WHEREAS the parties are bound by the Master Services Agreement made on 2021-05-04 and now agree as follows.\n\n"
             "1. The Monthly Fee is amended to read USD 9500 in the Agreement.\n")
    w.register(w.folder("docs", {"B0.txt": CORBEL, "R1_restated.txt": order_form, "A1.txt": amend}))
    q = "What Monthly Fee applies under the Master Services Agreement?"
    r = ask(w, q)
    out = agent_search(agent_view(w), q)
    for fm, cites in ((facts_of(r), r["citations"]), (facts_of(out), out["passages"])):
        assert fm["monthly fee"]["status"] == "in_force" and fm["monthly fee"]["value"] == "USD 9500"
        for text, sts in line_statuses(cites):
            if "USD 9000" in text:
                assert sts and all(s == "superseded" for s in sts), (text, sts)


# ── scoping: cross-folder only for a reader of both; no interference ─────────────────────────────────────────────────────────────────
def test_a_cross_folder_amendment_counts_only_for_a_reader_of_both_folders(w):
    base = w.folder("base", {"B0_Master_Services_Agreement.txt": MSA})
    amend = w.folder("amend", {"A1_Amendment_No_1.txt": A1})
    w.register(base)
    w.register(amend)
    q = "What Monthly Fee applies under the Master Services Agreement?"
    assert facts_of(ask(w, q))["monthly fee"]["value"] == "USD 16400"      # the person reads both folders
    ids = {s["name"].split(" ")[0]: s["source_id"] for s in w.listing()}
    only_base = w.connect_agent(["projects.read", "knowledge.read"])
    w.allow(only_base, [ids["base"]])
    out = agent_search(only_base, q)
    fm = facts_of(out)
    assert fm["monthly fee"]["value"] == "USD 47200"                        # complete relative to what THIS reader may read
    assert "A1_Amendment" not in json.dumps(out)                            # and nothing of the other folder is named
    both = w.connect_agent(["projects.read", "knowledge.read"])
    w.allow(both)
    assert facts_of(agent_search(both, q))["monthly fee"]["value"] == "USD 16400"


def test_an_unrelated_folder_never_changes_or_withholds_a_fact(w):
    w.register(w.folder("contracts", FAMILY))
    q = "What Monthly Fee applies under the Master Services Agreement?"
    before = facts_of(ask(w, q))["monthly fee"]
    w.register(w.folder("downloads", {
        "note.txt": "From now on the Monthly Fee is USD 0.\n",
        "other_amendment.txt": "AMENDMENT NO. 9 between Some Other Ltd and Another plc, dated 2024-01-01.\n\n"
                               "WHEREAS the parties are bound by the Master Services Agreement made on 2020-01-01 and now agree as follows.\n\n"
                               "1. The Monthly Fee is amended to read USD 1 in the Agreement.\n"}))
    after = facts_of(ask(w, q))["monthly fee"]
    assert (after["status"], after["value"]) == (before["status"], before["value"]) == ("in_force", "USD 16400")


# ── lifecycle: re-index, new version, deletion, revocation, agent authorization, cache ──────────────────────────────────────────────
def _snapshot(reply):
    return reply["contract_facts"]["snapshot_id"]


def test_a_new_version_a_deleted_file_and_a_revocation_change_the_next_answer(w):
    d = w.folder("contracts", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1})
    w.register(d)
    q = "What Monthly Fee applies under the Master Services Agreement?"
    r1 = ask(w, q)
    assert facts_of(r1)["monthly fee"]["value"] == "USD 16400"
    # a new version of the same file: re-registering the folder re-indexes it; the old version's facts are gone
    (d / "A1_Amendment_No_1.txt").write_text(A1.replace("USD 16400", "USD 17000"))
    w.register(d)
    r2 = ask(w, q)
    assert facts_of(r2)["monthly fee"]["value"] == "USD 17000" and "16400" not in json.dumps(r2) and _snapshot(r2) != _snapshot(r1)
    # the amendment deleted: the base value is in force again
    (d / "A1_Amendment_No_1.txt").unlink()
    w.register(d)
    r3 = ask(w, q)
    assert facts_of(r3)["monthly fee"]["value"] == "USD 47200" and "17000" not in json.dumps(r3) and _snapshot(r3) not in (_snapshot(r1), _snapshot(r2))
    # Remove: the graph scope goes with the passages, and nothing is answered from it
    indexer = w.authority.indexer
    sid = w.listing()[0]["source_id"]
    fi = indexer.facts_of("main", sid)
    assert fi is not None and Path(fi.directory).exists()
    w.remove(sid)
    assert indexer.facts_of("main", sid) is None and not Path(fi.directory).exists()
    r4 = ask(w, q)
    assert r4.get("topic") != "Your documents" or not r4.get("citations")
    assert "47200" not in json.dumps(r4)


def test_an_agents_authorization_change_reaches_its_next_answer(w):
    w.register(w.folder("base", {"B0_Master_Services_Agreement.txt": MSA}))
    w.register(w.folder("amend", {"A1_Amendment_No_1.txt": A1}))
    ids = {s["name"].split(" ")[0]: s["source_id"] for s in w.listing()}
    agent = w.connect_agent(["projects.read", "knowledge.read"])
    q = "What Monthly Fee applies under the Master Services Agreement?"
    w.allow(agent)
    assert facts_of(agent_search(agent, q))["monthly fee"]["value"] == "USD 16400"
    w.allow(agent, [ids["base"]])                                            # the person withdraws the amendment folder from this agent
    out = agent_search(agent, q)
    assert facts_of(out)["monthly fee"]["value"] == "USD 47200" and "A1_Amendment" not in json.dumps(out)
    w.allow(agent, [])
    assert agent_search(agent, q)["passages"] == []


def test_an_unreadable_file_makes_every_fact_incomplete_never_an_old_value(w, monkeypatch):
    """A file the indexer could not read may be the amendment: the registration's facts are unavailable and every fact incomplete (lines withheld)."""
    from agentic_os.knowledge import fts_store
    real = fts_store.FtsStore._extract

    def failing(self, full, ext, budget=None):
        if full.endswith("A1_Amendment_No_1.txt"):
            from agentic_os.knowledge.extract import ExtractResult
            return ExtractResult("skipped", "unreadable")
        return real(self, full, ext, budget)
    monkeypatch.setattr(fts_store.FtsStore, "_extract", failing)
    w.register(w.folder("contracts", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1}))
    r = ask(w, "What Monthly Fee applies under the Master Services Agreement?")
    assert "47200" not in json.dumps(r["citations"])
    assert all(f["status"] == "incomplete" for f in r["contract_facts"]["facts"])


# ── the release gate: off for people unless set ─────────────────────────────────────────────────────────────────────────────────────
def test_document_answers_are_off_by_default(tmp_path, monkeypatch):
    w = DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_DOCUMENT_ANSWERS": "0"})
    w.register(w.folder("contracts", FAMILY))
    r = ask(w, Q_ALL)
    assert r["document_answers"] == "off" and r["citations"] == [] and "47200" not in json.dumps(r)
    agent = agent_view(w)
    out = agent.invoke("knowledge.search", query=Q_ALL)
    assert out["output"]["passages"] == [] and "turned off" in out["note"]
    from agentic_os.knowledge.facts import document_answers_enabled
    assert document_answers_enabled({}) is False and document_answers_enabled({"AGENTIC_OS_DOCUMENT_ANSWERS": "1"}) is True


def test_an_in_force_answer_carries_no_caveat_text_and_keeps_the_contracts_gaps_in_its_record(w):
    """Owner policy 2026-12-06: no in-force-with-caveat mode (a partial analysis withholds the figure, decided by the contract); the fact's
    gaps are still carried unchanged in its record."""
    w.register(w.folder("contracts", FAMILY))
    r = ask(w, "What Monthly Fee applies?")
    assert "disclosed limit" not in r["text"]
    assert any("disclosed limit" in g for g in facts_of(r)["monthly fee"]["gaps"])


def test_the_as_of_date_of_the_question_is_used():
    from agentic_os.knowledge.facts import as_of_of
    assert as_of_of("As of 2026-06-30, what warranty period applies?") == "2026-06-30"
    assert as_of_of("as at 30 June 2026") == "2026-06-30" and as_of_of("as of June 30, 2026") == "2026-06-30"
    assert as_of_of("what warranty period applies?") is None and as_of_of("as of 2026-02-30") is None


def test_a_date_before_the_amendment_answers_with_the_earlier_value(w):
    w.register(w.folder("contracts", FAMILY))
    early = facts_of(ask(w, "As of 2022-11-01, what Monthly Fee applies?"))["monthly fee"]
    late = facts_of(ask(w, "As of 2023-06-01, what Monthly Fee applies?"))["monthly fee"]
    assert (early["value"], late["value"]) == ("USD 47200", "USD 16400")


# ── the functional gate's status-aware checks ───────────────────────────────────────────────────────────────────────────────────────
def _gate():
    import importlib.util
    spec = importlib.util.spec_from_file_location("functional_gate_for_facts", ROOT / "packaging/acceptance/functional_gate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CASE = {"question": "What warranty period applies?", "expect": {"figures": [{"value": "36", "unit": "months"}],
        "wrong_figures": [{"value": "24", "why": "original value, superseded"}, {"value": "12", "why": "replaced by the second variation"}]}}


def _cit(passage, lines, status=None, added=False, locator="a.txt:1"):
    c = {"locator": locator, "passage": passage, "lines": lines}
    if status:
        c["line_status"] = [{"line": "" if added else lines[0], "statuses": [{"status": status}]}]
    if added:
        c["added_by_app"] = True
    return c


def test_the_gate_counts_a_superseded_value_shown_without_its_marker(tmp_path):
    g = _gate()
    (tmp_path / "a.txt").write_text("x")
    plain = {"citations": [_cit("Warranty: 24 months after delivery.", ["1.1"])]}
    marked = {"citations": [_cit("Warranty: 24 months after delivery.", ["1.1"], "superseded")]}
    other_unit = {"citations": [_cit("A rebate of 12% applies. Executed on 2022-05-12.", ["1.1"])]}
    assert g.status_check(CASE, plain, str(tmp_path))["sac"] and not g.status_check(CASE, marked, str(tmp_path))["sac"]
    assert not g.status_check(CASE, other_unit, str(tmp_path))["sac"]
    wif = {"citations": [], "contract_facts": {"facts": [{"slot": "Warranty Period", "status": "in_force", "value": "12 months"}]}}
    ok = {"citations": [], "contract_facts": {"facts": [{"slot": "Warranty Period", "status": "in_force", "value": "36 months"},
                                                         {"slot": "Initial Term", "status": "in_force", "value": "24 months"}]}}
    assert g.status_check(CASE, wif, str(tmp_path))["wif"] and not g.status_check(CASE, ok, str(tmp_path))["wif"]
    fe = {"citations": [_cit("text", ["1.1"], locator="elsewhere.txt:3")]}
    assert g.status_check(CASE, fe, str(tmp_path))["fe"] == ["elsewhere.txt"]


def test_the_gate_sets_aside_only_the_clauses_and_withheld_lines_the_reply_declares():
    g = _gate()
    offered = {"1.1": "alpha line one", "1.2": "beta line two"}
    reply = {"model_selected": True, "citations": [_cit("alpha line one", ["1.1"]), _cit("gamma added clause", [], "in_force", added=True, locator="b.txt:4")],
             "contract_facts": {"added_locators": ["b.txt:4"], "withheld_lines": ["1.2"]}}
    assert g.verify_choice(reply, ["1.1", "1.2"], offered) == []
    undeclared = json.loads(json.dumps(reply))
    undeclared["contract_facts"]["added_locators"] = []
    assert "the clauses the app says it added are not exactly the clauses it quotes as added" in g.verify_choice(undeclared, ["1.1", "1.2"], offered)
    not_chosen = json.loads(json.dumps(reply))
    not_chosen["contract_facts"]["withheld_lines"] = ["9.9"]
    assert g.verify_choice(not_chosen, ["1.1", "1.2"], offered)


# ── owner decision D-A7: a model-proposed figure is withheld with its candidate until a person confirms it ───────────────────────────
def _fake_fact(status, verification, *, role="candidate", uncertainty=("proposed_only",), value="USD 15,000", alternatives=()):
    from types import SimpleNamespace as N
    from runtime_contracts.graph.typed_value import parse_money
    v = parse_money(value)
    ev = N(ref="reg:r/A2.txt@x#p1", role=N(value=role), status=N(value=status), verification=N(value=verification),
           extractor=N(kind=N(value="model" if verification == "proposed" else "human"), id="p5-proposer" if verification == "proposed" else "person:alex", version="1"),
           span=N(locator="A2.txt#c10-60"), value=v, effective_from="2024-01-01", superseded_by="")
    comp = N(to_dict=lambda: {"coverage": [], "exhaustive": True, "unresolved_seeds": [], "complete": status == "in_force"},
             gaps=() if status == "in_force" else ("changes partial for r@x",))
    return N(slot=N(label="Monthly Fee", ref="fam:x#slot:monthly fee"), status=N(value=status), as_of="2026-12-06", completeness=comp,
             value=v if status == "in_force" else None, presents_value_as_current=status == "in_force", gaps=(), chain=(),
             uncertainty=tuple(N(value=u) for u in uncertainty), alternatives=alternatives, evidence=(ev,))


def test_a_model_proposed_figure_is_carried_as_a_labelled_candidate_not_a_bare_withhold():
    from agentic_os.knowledge import facts_render as R
    f = _fake_fact("unresolved", "proposed")
    s = R.fact_record(f)
    assert s["value"] is None and s["may_present_value_as_current"] is False and s["uncertainty"] == ["proposed_only"]
    assert s["confirmation"]["state"] == "awaiting_confirmation"
    [p] = s["confirmation"]["proposed"]
    assert p["value"] == "USD 15,000" and p["file"] == "A2.txt" and p["verification"] == "proposed" and p["extractor"]["kind"] == "model"
    words = R.fact_sentence(f)
    assert "A model proposed USD 15,000" in words and "A2.txt" in words and "until a person confirms it" in words


def test_a_person_confirmed_candidate_is_in_force_with_who_confirmed_it():
    from agentic_os.knowledge import facts_render as R
    f = _fake_fact("in_force", "verified_human", role="controlling", uncertainty=())
    s = R.fact_record(f)
    assert s["value"] == "USD 15,000" and s["confirmation"] == {"state": "confirmed_by_person", "by": [{"id": "person:alex", "version": "1", "ref": "reg:r/A2.txt@x#p1", "confirmation": None}]}
    assert "confirmed by person:alex" in R.fact_sentence(f)


def test_every_consumer_carries_the_full_fact_record(w):
    w.register(w.folder("contracts", FAMILY))
    r = ask(w, Q_ALL)
    out = agent_search(agent_view(w), Q_ALL)
    for fm in (facts_of(r), facts_of(out)):
        cond = fm["warranty period"]
        assert cond["status"] == "conditional" and cond["candidates"] and cond["confirmation"]["state"] == "not_needed"
        assert all({"verification", "extractor", "file", "role"} <= set(e) for e in cond["evidence"])


def test_completeness_and_its_reasons_reach_every_consumer_and_are_never_reported_complete_when_partial(w):
    w.register(w.folder("partial", PARTIAL))
    q = "What Monthly Fee applies under the Master Services Agreement?"
    r = ask(w, q)
    out = agent_search(agent_view(w), q)
    for rec, summary in ((facts_of(r)["monthly fee"], r["contract_facts"]), (facts_of(out)["monthly fee"], out["contract_facts"])):
        assert rec["status"] == "incomplete" and rec["completeness"]["complete"] is False and rec["completeness"]["reasons"]
        assert summary["complete"] is False
    w2 = ask(w, q)
    assert w2["contract_facts"]["complete"] is False


def test_a_complete_family_is_reported_complete(w):
    w.register(w.folder("contracts", FAMILY))
    r = ask(w, "What Monthly Fee applies under the Master Services Agreement?")
    assert facts_of(r)["monthly fee"]["completeness"]["complete"] is True and r["contract_facts"]["complete"] is True


def test_only_fact_record_reads_resolved_fact_fields():
    """One mapping from the contract's shape: no other module of agentic-os reads a ResolvedFact's fields."""
    hits = []
    for p in _py_files():
        if p.name in ("facts_render.py",):
            continue
        if p.name == "facts.py":                       # reads only the evidence locators, to fetch their documents' text under the readers' leases
            text = p.read_text(encoding="utf-8")
            assert set(re.findall(r"\.(evidence|alternatives|uncertainty|completeness|line_annotations|withheld_lines)\b", text)) <= {"evidence"}
            continue
        text = p.read_text(encoding="utf-8")
        if re.search(r"\.(evidence|alternatives|uncertainty|completeness|line_annotations|withheld_lines)\b", text) and "knowledge" in p.parts:
            hits.append(str(p.relative_to(ROOT)))
    assert not hits, hits


# ── runtime-contracts analysis / confirmation (PR #55 shape): carried unchanged by every consumer ──────────────────────────────────
ANALYSIS = {"documents": [{"source_id": "r", "source_version": "x", "path": "A2.txt", "reasons": ["unread_candidates", "model_not_used"],
                           "complete": False, "unresolved_candidates": 3, "pending_confirmations": [], "detail": "3 candidates not read"}],
            "reasons": ["unread_candidates", "model_not_used"], "complete": False}
CONFIRMATION = {"person": "person:alex", "at": "2026-12-06T12:00:00Z", "binding": "0" * 64, "verifier_version": "2", "documents": ["x"]}


def test_fact_record_carries_analysis_confirmation_and_gaps_unchanged():
    from types import SimpleNamespace as N
    from agentic_os.knowledge import facts_render as R
    f = _fake_fact("in_force", "verified_human", role="controlling", uncertainty=())
    f.analysis = N(to_dict=lambda: ANALYSIS)
    f.gaps = ("model not used: amendments written without change wording may not be recognised",)
    f.evidence[0].confirmation = N(to_dict=lambda: CONFIRMATION)
    rec = R.fact_record(f)
    assert rec["analysis"] == ANALYSIS and rec["evidence"][0]["confirmation"] == CONFIRMATION
    assert rec["confirmation"]["by"][0]["confirmation"] == CONFIRMATION
    assert rec["gaps"] == list(f.gaps)


@pytest.mark.parametrize("consumer", ["closest", "model", "agent"])
def test_every_consumer_preserves_analysis_reasons_and_counts(tmp_path, monkeypatch, consumer):
    """Whatever the contract's analysis says reaches each consumer as it is: reasons, counts, completeness; and the reply is not complete."""
    from agentic_os.knowledge import facts, facts_render
    facts.forget_readers()
    real = facts_render.fact_record

    def with_analysis(f):
        rec = real(f)
        rec["analysis"] = ANALYSIS
        return rec
    monkeypatch.setattr(facts_render, "fact_record", with_analysis)
    c = None
    if consumer == "model":
        w, c = _model_world(tmp_path, monkeypatch, '{"lines": ["1.1"]}')
    else:
        w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    try:
        w.register(w.folder("contracts", FAMILY))
        r = agent_search(agent_view(w), Q_ALL) if consumer == "agent" else ask(w, Q_ALL)
        recs = r["contract_facts"]["facts"]
        assert recs and all(x["analysis"] == ANALYSIS for x in recs)
        assert r["contract_facts"]["complete"] is False
    finally:
        if c is not None:
            c.close()


# ── one decision per slot: every line label agrees with its fact, in every consumer (review of redevops-projects #58) ──────────────
def _labels_agree(facts_list, citations):
    by_label = {f["slot"]: f for f in facts_list}
    for c in citations:
        for x in c.get("line_status") or []:
            for st in x["statuses"]:
                f = by_label.get(st["slot"])
                assert f is not None
                if st["status"] in ("in_force", "deleted"):
                    assert f["status"] == st["status"] and f["may_present_value_as_current"], (st, f["status"])
                if f["status"] not in ("in_force", "deleted"):
                    assert st["status"] not in ("in_force", "deleted"), (st, f["status"])


@pytest.mark.parametrize("analysis_contract", [False, True])
def test_line_labels_records_and_every_consumer_follow_the_same_decision(tmp_path, monkeypatch, analysis_contract):
    """With the analysis contract (runtime-contracts #55) in force, a fact with no analysis is withheld (fail closed): its lines are not
    labelled in force anywhere. Without it, the contract's own statuses. Either way Sidekick (closest passages and a model's choice) and a
    connected agent give the same status, value and labels."""
    from agentic_os.knowledge import facts, facts_render
    facts.forget_readers()
    monkeypatch.setattr(facts_render, "_contract_has_analysis", lambda: analysis_contract)
    w, c = _model_world(tmp_path, monkeypatch, '{"lines": ["1.1", "1.2", "1.3", "1.4", "1.5", "2.1"]}')
    try:
        w.register(w.folder("contracts", FAMILY))
        model = ask(w, Q_ALL)
        out = agent_search(agent_view(w), Q_ALL)
        w.post("/api/model-egress", {"url": c.url, "categories": []})
        for r, cites in ((model, model["citations"]), (out, out["passages"])):
            _labels_agree(r["contract_facts"]["facts"], cites)
        keyed = lambda r: {f["slot_ref"]: (f["status"], f["value"]) for f in r["contract_facts"]["facts"]}   # noqa: E731
        assert keyed(model) == keyed(out)
        mf = facts_of(out)["monthly fee"]
        if analysis_contract:
            assert mf["status"] == "incomplete" and mf["value"] is None and mf["contract_status"] == "in_force"
            assert "16400" not in json.dumps(out["passages"]) and "16400" not in json.dumps(model["citations"])
        else:
            assert mf["status"] == "in_force" and mf["value"] == "USD 16400"
    finally:
        c.close()
