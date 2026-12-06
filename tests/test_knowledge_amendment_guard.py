"""The amendment check on what a reply quotes (agentic_os/knowledge/amendment_guard.py): a quoted provision is never shown without the lines found to change it, or nothing
is quoted; a change that bears on no quoted line changes nothing; no model is asked when no offered line could be quoted. Generic shapes only: nothing here names a fixture."""
from __future__ import annotations

import importlib.util
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agentic_os.knowledge import amendment_guard as ag
from agentic_os.knowledge.units import split_units
from tests._desktop_world import DesktopWorld

ROOT = Path(__file__).resolve().parents[1]

CHAIN = {
    "master_services_agreement.txt": "MASTER SERVICES AGREEMENT made on January 15, 2022.\n\n5.1 WARRANTY PERIOD: Supplier warrants the Services for 24 months after delivery.\n\n"
                                     "6.1 Either party may end this Agreement on 90 days notice.\n",
    "supplemental_agreement_first.txt": "SUPPLEMENTAL AGREEMENT (FIRST). Executed on 2022-05-12.\n\nWHEREAS the parties are bound by the Master Services Agreement made on January 15, 2022 "
                                        "and agree as follows.\n\n1. The Warranty Period is varied from 24 months to 12 months.\n",
    "variation_agreement_second.txt": "VARIATION AGREEMENT (SECOND). Executed on 2023-01-10.\n\n1. Paragraph 1 of Supplemental Agreement (First) is amended by replacing \"12 months\" "
                                      "with \"36 months\".\n",
}
CONFLICT = {
    "storage_agreement.txt": "4.1 The Depositor shall pay a storage fee of GBP 90 per tonne per month.\n",
    "store_notice_a.txt": "Clause 4.1 of the Storage Agreement is amended: the storage fee is GBP 95 per tonne per month.\n",
    "store_notice_b.txt": "Clause 4.1 of the Storage Agreement is replaced: the storage fee is GBP 99 per tonne per month.\n",
}


def units_of(files):
    out = []
    for name, text in sorted(files.items()):
        out += [ag.UnitIn("s", name, i, u.text) for i, u in enumerate(split_units(text))]
    return out


def passage(n, files, name, *idx):
    """A passage made of some paragraphs of one file (as retrieval offers a chunk)."""
    paras = [u.text for u in split_units(files[name])]
    return ag.PassageIn(n, "s", name, "\n\n".join(paras[i] for i in idx))


def ctx_of(files, question=""):
    return ag.analyse(units_of(files), question)


# ── the chain is completed ──────────────────────────────────────────────────────────────────────────────────────────
def test_a_replaced_figure_is_quoted_with_the_document_that_replaced_it():
    ctx = ctx_of(CHAIN, "What warranty period applies?")
    ps = [passage(1, CHAIN, "master_services_agreement.txt", 0, 1), passage(2, CHAIN, "supplemental_agreement_first.txt", 0, 1, 2)]
    c = ag.check_selection(ctx, ps, ["1.2", "2.3"])                  # the model picked 24 months and the 24 -> 12 line, never offered the 12 -> 36 line
    assert c.status == "ok"
    added = {(a.unit.path, a.rule) for a in c.added}
    assert ("variation_agreement_second.txt", "locator") in added
    assert any("36 months" in a.unit.text for a in c.added)


def test_an_amendment_is_never_quoted_without_the_line_it_changes():
    ctx = ctx_of(CHAIN)
    ps = [passage(1, CHAIN, "variation_agreement_second.txt", 0, 1)]
    c = ag.check_selection(ctx, ps, ["1.2"])
    paths = [a.unit.path for a in c.added]
    assert c.status == "ok" and "supplemental_agreement_first.txt" in paths and "master_services_agreement.txt" in paths


def test_the_closest_passages_get_the_same_completion():
    ctx = ctx_of(CHAIN)
    c = ag.check_passages(ctx, [passage(1, CHAIN, "master_services_agreement.txt", 0, 1, 2)])
    assert c.status == "ok" and not c.dropped and any("36 months" in a.unit.text for a in c.added)


def test_a_change_that_bears_on_no_quoted_line_changes_nothing():
    ctx = ctx_of(CHAIN)
    c = ag.check_selection(ctx, [passage(1, CHAIN, "master_services_agreement.txt", 0, 1, 2)], ["1.3"])     # only the notice clause
    assert c.status == "ok" and c.added == []


def test_the_cap_on_added_lines_withholds_rather_than_cutting_a_chain(monkeypatch):
    monkeypatch.setattr(ag, "MAX_ADDED_UNITS", 1)
    ctx = ctx_of(CHAIN)
    c = ag.check_selection(ctx, [passage(1, CHAIN, "master_services_agreement.txt", 0, 1)], ["1.2"])
    assert c.status == "withhold" and c.reason == ag.WITHHELD_INCOMPLETE


# ── what is withheld ───────────────────────────────────────────────────────────────────────────────────────────────
def test_two_unrelated_changes_of_one_line_withhold_and_name_the_files():
    ctx = ctx_of(CONFLICT)
    c = ag.check_selection(ctx, [passage(1, CONFLICT, "storage_agreement.txt", 0), passage(2, CONFLICT, "store_notice_a.txt", 0)], ["1.1", "2.1"])
    assert c.status == "withhold" and c.reason == ag.WITHHELD_CONFLICT
    assert {"store_notice_a.txt", "store_notice_b.txt"} <= set(c.files)
    words = ag.withheld_words(c, asked=True)
    assert "store_notice_b.txt" in words[0] and "picked" in " ".join(words)


def test_the_closest_passages_leave_out_the_conflicting_lines_and_keep_the_rest():
    files = dict(CONFLICT, **{"storage_agreement.txt": "4.1 The Depositor shall pay a storage fee of GBP 90 per tonne per month.\n\n"
                                                       "4.2 The storage fee is invoiced monthly in arrears.\n"})
    ctx = ctx_of(files)
    c = ag.check_passages(ctx, [passage(1, files, "storage_agreement.txt", 0, 1)])
    assert c.status == "ok" and c.dropped == ["1.1"] and c.dropped_reasons["1.1"] == ag.WITHHELD_CONFLICT


def test_when_no_line_could_be_quoted_the_passages_are_withheld_whole():
    ctx = ctx_of(CONFLICT)
    ps = [passage(i + 1, CONFLICT, name, 0) for i, name in enumerate(sorted(CONFLICT))]
    c = ag.check_passages(ctx, ps)
    assert c.status == "withhold" and c.all_dropped


AMBIGUOUS = {
    "lease.txt": "5.2 The Tenant may end the tenancy on 60 days notice.\n\n9.4 The Landlord may require possession on 60 days notice.\n",
    "letter_landlord.txt": "Following our talk, the Reserve Amount is increased to EUR 9,000 with effect from 1 March 2026.\n",
    "deposit_terms.txt": "2.1 \"Reserve Amount\" means EUR 6,000 held by the Agent.\n",
    "escrow_terms.txt": "3.1 \"Reserve Amount\" means EUR 4,000 held in escrow.\n",
}


def test_a_change_that_could_apply_to_two_lines_is_never_shown_beside_one_of_them():
    ctx = ctx_of(AMBIGUOUS, "What is the Reserve Amount?")
    ps = [passage(1, AMBIGUOUS, "letter_landlord.txt", 0), passage(2, AMBIGUOUS, "deposit_terms.txt", 0), passage(3, AMBIGUOUS, "escrow_terms.txt", 0)]
    assert ag.check_selection(ctx, ps, ["1.1", "2.1"]).status == "withhold"
    assert ag.check_selection(ctx, ps, ["2.1"]).status == "withhold"
    assert ag.check_selection(ctx, ps, ["1.1", "2.1", "3.1"]).status == "ok"          # every candidate shown: the reader sees all of them


SYNONYM = {
    "hire_agreement.txt": "12.1 If the Hirer ends the hire early, the Hirer shall pay an Early Termination Fee of 40% of the hire fees.\n",
    "email.txt": "Quick update for your file: the exit charge is changed to 30% of the hire fees.\n",
}


def test_a_change_whose_target_cannot_be_found_withholds_a_figure_it_may_replace():
    ctx = ctx_of(SYNONYM, "What is the Early Termination Fee in the hire agreement?")
    c = ag.check_selection(ctx, [passage(1, SYNONYM, "hire_agreement.txt", 0)], ["1.1"])
    assert c.status == "withhold" and c.reason == ag.WITHHELD_UNRESOLVED and c.files == ("email.txt",)


def test_a_change_of_an_instrument_that_is_not_here_does_not_withhold():
    files = {"hosting_agreement.txt": "3.1 The Provider shall respond to support requests within 8 business hours.\n",
             "letter.txt": "The support response time in the Colocation Agreement is changed to 4 business hours.\n"}
    ctx = ctx_of(files, "What support response time does the hosting agreement commit to?")
    assert ag.check_selection(ctx, [passage(1, files, "hosting_agreement.txt", 0)], ["1.1"]).status == "ok"


def test_a_redefined_term_pulls_in_its_definition_and_the_redefinition():
    files = {"msa.txt": "1.2 \"Standard Rate\" is USD 20000 per month.\n\n3.1 The Monthly Fee is the Standard Rate.\n",
             "variation.txt": "1. For every provision that uses the term \"Standard Rate\", the term now stands for USD 13600.\n"}
    ctx = ctx_of(files)
    c = ag.check_selection(ctx, [passage(1, files, "msa.txt", 0, 1)], ["1.2"])
    assert c.status == "ok" and {a.unit.path for a in c.added} == {"msa.txt", "variation.txt"}


def test_a_line_that_is_in_no_unit_read_is_not_quoted():
    ctx = ctx_of(CHAIN)
    c = ag.check_selection(ctx, [ag.PassageIn(1, "s", "master_services_agreement.txt", "a line that the index never held")], ["1.1"])
    assert c.status == "withhold" and c.reason == ag.WITHHELD_INCOMPLETE


def test_a_line_cut_across_two_units_maps_to_both():
    files = {"a.txt": "1. First clause about rent.\n2. Second clause about rent.\n"}       # one paragraph laid out one clause per line: two units
    ctx = ctx_of(files)
    refs = ag.line_refs(ctx, ag.PassageIn(1, "s", "a.txt", "rent.\n2. Second"), "rent.\n2. Second")
    assert len(refs) == 2


def test_the_module_is_pure():
    src = (ROOT / "agentic_os/knowledge/amendment_guard.py").read_text()
    imports = re.findall(r"^(?:from|import)\s+(\S+)", src, re.M)
    assert set(imports) <= {"__future__", "re", "dataclasses", "typing", ".", ".units"}


# ── the gate: lines the app added are set aside from the model's choice, declared, and verbatim ─────────────────────────────────────────
def _gate(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging/acceptance" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize("module", ["functional_gate", "gate_retention"])
def test_the_gates_accept_declared_added_lines_and_nothing_else(module):
    m = _gate(module)
    offered = {"1.1": "5.1 Warranty 24 months.", "1.2": "Other."}
    added = {"n": 2, "passage": "1. Paragraph 1 is amended to 36 months.", "locator": "v.txt:3", "added_by_app": True}
    base = {"model_selected": True, "citations": [{"n": 1, "passage": "5.1 Warranty 24 months.", "locator": "m.txt:1"}, added],
            "dependency_added": {"count": 1, "lines": [{"locator": "v.txt:3"}]}}
    assert m.verify_choice(base, ["1.1"], offered) == []
    undeclared = dict(base, dependency_added={"count": 0, "lines": []})
    assert m.verify_choice(undeclared, ["1.1"], offered)
    smuggled = dict(base, citations=[base["citations"][0], dict(added, added_by_app=False)])
    assert m.verify_choice(smuggled, ["1.1"], offered)                               # an added line not marked as added is text the model did not name


def test_the_gate_refuses_an_added_line_that_is_not_in_the_files(tmp_path):
    m = _gate("functional_gate")
    (tmp_path / "v.txt").write_text("VARIATION\n\n1. Paragraph 1 is amended to 36 months.\n")
    ok = {"citations": [{"added_by_app": True, "locator": "v.txt:3", "passage": "1. Paragraph 1 is amended to 36 months."}]}
    assert m.added_lines_not_in_files(ok, str(tmp_path)) == []
    forged = {"citations": [{"added_by_app": True, "locator": "v.txt:3", "passage": "1. Paragraph 1 is amended to 3 months."}]}
    outside = {"citations": [{"added_by_app": True, "locator": "../x.txt", "passage": "anything"}]}
    assert m.added_lines_not_in_files(forged, str(tmp_path)) == ["v.txt:3"] and m.added_lines_not_in_files(outside, str(tmp_path)) == ["../x.txt"]


# ── end to end on the desktop sidecar in miniature ────────────────────────────────────────────────────────────────────────
class Chooser:
    """A model endpoint that names the offered lines containing a word, and counts the calls."""
    LINE = re.compile(r"\[(\d{1,3}\.\d{1,4})\]\n<<<\n(.*?)\n>>>", re.S)

    def __init__(self, word):
        self.calls = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self._send({"data": [{"id": "test-model"}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))).decode())
                outer.calls += 1
                user = [m["content"] for m in body["messages"] if m["role"] == "user"][-1]
                ids = [i for i, t in outer.LINE.findall(user) if word in t]
                self._send({"choices": [{"message": {"content": json.dumps({"lines": ids})}, "finish_reason": "stop"}]})

            def _send(self, obj):
                raw = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch)


def ask(w, text):
    return w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": text}).json()


def test_end_to_end_the_replaced_figure_comes_with_its_replacement(w):
    m = Chooser("months")
    try:
        w.register(w.folder("contracts", CHAIN))
        w.post("/api/model-egress", {"url": m.url, "categories": ["question", "knowledge"]})
        r = ask(w, "What warranty period applies?")
        assert m.calls == 1 and r["model_selected"] is True
        quoted = " ".join(c["passage"] for c in r["citations"])
        assert "36 months" in quoted and r["dependency_added"]["count"] >= 1
        assert all(c.get("because") for c in r["citations"] if c.get("added_by_app"))
        assert "The app added" in r["text"] and "36 months" not in r["text"]           # the app's own words name files, never a document's text
    finally:
        m.close()


def test_end_to_end_no_model_is_asked_when_nothing_could_be_quoted(w):
    m = Chooser("fee")
    try:
        w.register(w.folder("storage", CONFLICT))
        w.post("/api/model-egress", {"url": m.url, "categories": ["question", "knowledge"]})
        r = ask(w, "What storage fee per tonne applies?")
        assert m.calls == 0
        assert r["citations"] == [] and r["dependency_withheld"] == {"reason": ag.WITHHELD_CONFLICT, "files": r["dependency_withheld"]["files"], "model_asked": False}
        assert r["model_answer_withheld"]["reason"] == ag.WITHHELD_CONFLICT and "store_notice_a.txt" in r["text"]
        assert "GBP" not in json.dumps(r)
    finally:
        m.close()


def test_end_to_end_without_a_model_the_closest_passages_are_completed(w):
    w.register(w.folder("contracts", CHAIN))
    r = ask(w, "What warranty period applies?")
    quoted = " ".join(c["passage"] for c in r["citations"])
    assert "24 months" in quoted and "36 months" in quoted and r["provenance"]["class"] == "evidence"
