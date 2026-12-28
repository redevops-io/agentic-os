"""A document edited on disk is never answered from its old version; the test-build fault injection cannot be switched on in production.

* Between two questions a file of a registered folder changes. The second answer withholds the folder's facts (``not_processed``) while the
  folder is read again in the background, through the same indexing pass (Context Runtime's indexer re-reads changed documents only), and
  never shows the old figure as current; once the re-index has finished the new figure is answered. A deleted file is noticed the same way.
* ``agentic_os/knowledge/test_faults.py`` works only in a fault-injection TEST build (``REDEVOPS_TEST_FAULT_BUILD=1`` at build time writes
  ``agentic_os/knowledge/_test_build.py``). Here, as in a production build, that module does not exist: no environment variable or request
  switches a fault on, and the route is not mounted.
"""
from __future__ import annotations

import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

from tests._desktop_world import DesktopWorld

pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")

from tests.test_contract_facts_consumer import A1, MSA, ask, facts_of  # noqa: E402

Q = "What Monthly Fee applies under the Master Services Agreement?"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def w(tmp_path, monkeypatch):
    from agentic_os.knowledge import facts
    facts.forget_readers()
    return DesktopWorld(tmp_path, monkeypatch, apps=True)


def _store(w):
    idx = w.authority.indexer
    return next(iter(idx._stores.values()))


def _wait_reindexed(w, timeout=20.0):
    end = time.time() + timeout
    while _store(w)._reindexing.is_set() and time.time() < end:
        time.sleep(0.05)
    assert not _store(w)._reindexing.is_set()


def _edit(path: Path, text: str) -> None:
    path.write_text(text)
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))      # a visible change of time even on a coarse clock


def test_an_edited_document_is_never_answered_from_its_old_version(w):
    d = w.folder("contracts", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1})
    w.register(d)
    first = ask(w, Q)
    assert facts_of(first)["monthly fee"]["value"] == "USD 16400"
    _edit(d / "A1_Amendment_No_1.txt", A1.replace("USD 16400", "USD 17000"))
    second = ask(w, Q)
    assert "16400" not in json.dumps(second.get("citations")) and "USD 16400" not in second["text"]
    shown = [f for f in (second.get("contract_facts") or {}).get("facts") or [] if f.get("may_present_value_as_current")]
    assert all(f["value"] != "USD 16400" for f in shown)
    if second.get("contract_facts_withheld"):
        assert second["contract_facts_withheld"]["reason"] == "not_processed"
    _wait_reindexed(w)
    third = ask(w, Q)
    assert facts_of(third)["monthly fee"]["value"] == "USD 17000" and "16400" not in json.dumps(third)
    assert third["contract_facts"]["snapshot_id"] != first["contract_facts"]["snapshot_id"]


def test_a_deleted_document_is_noticed_before_answering(w):
    d = w.folder("contracts", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1})
    w.register(d)
    assert facts_of(ask(w, Q))["monthly fee"]["value"] == "USD 16400"
    (d / "A1_Amendment_No_1.txt").unlink()
    second = ask(w, Q)
    assert "16400" not in json.dumps(second.get("citations"))
    _wait_reindexed(w)
    assert facts_of(ask(w, Q))["monthly fee"]["value"] == "USD 47200"


def test_an_agent_is_withheld_too_while_the_document_is_read_again(w):
    d = w.folder("contracts", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1})
    w.register(d)
    agent = w.connect_agent(["projects.read", "knowledge.read"])
    w.allow(agent)
    _store_before = ask(w, Q)
    _edit(d / "A1_Amendment_No_1.txt", A1.replace("USD 16400", "USD 18000"))
    out = agent.invoke("knowledge.search", query=Q)["output"]
    assert "16400" not in json.dumps(out.get("passages"))
    _wait_reindexed(w)
    out = agent.invoke("knowledge.search", query=Q)["output"]
    assert facts_of(out)["monthly fee"]["value"] == "USD 18000"


# ── fault injection: a test build only ─────────────────────────────────────────────────────────────────────────────────────────
def test_this_repository_and_a_production_build_have_no_fault_switch(w, monkeypatch):
    from agentic_os.knowledge import test_faults
    assert not (ROOT / "agentic_os" / "knowledge" / "_test_build.py").exists()
    for k in ("REDEVOPS_TEST_FAULT_BUILD", "AGENTIC_OS_TEST_FAULTS", "AGENTIC_OS_FAULTS"):
        monkeypatch.setenv(k, "1")
    assert test_faults.build_enabled() is False and test_faults.active() is None
    with pytest.raises(PermissionError):
        test_faults.set_faults(["timeout"])
    r = w.post("/api/test/fact-faults", {"faults": ["timeout"]})
    assert r.status_code in (404, 405)
    # no release, signing or packaging workflow builds a fault-injection sidecar; the one qualification step that does builds a separate
    # test binary (FAULT_SIDECAR), never the candidate it qualifies
    for wf in (ROOT / ".github" / "workflows").glob("*.yml"):
        text = wf.read_text(encoding="utf-8")
        if wf.name == "desktop-candidate-acceptance.yml":
            assert text.count("REDEVOPS_TEST_FAULT_BUILD") == 1 and "fault-injection TEST build" in text and "FAULT_SIDECAR=" in text
            continue
        assert "REDEVOPS_TEST_FAULT_BUILD" not in text, wf.name


@pytest.mark.parametrize("fault", ["timeout", "not_processed"])
def test_in_a_test_build_the_harness_can_make_answers_fail(tmp_path, monkeypatch, fault):
    """Stands in the module a fault-injection build writes; then the route exists and the fault withholds every answer."""
    mod = types.ModuleType("agentic_os.knowledge._test_build")
    mod.ENABLED = True
    monkeypatch.setitem(sys.modules, "agentic_os.knowledge._test_build", mod)
    import agentic_os.knowledge as K
    monkeypatch.setattr(K, "_test_build", mod, raising=False)
    from agentic_os.knowledge import facts, test_faults
    facts.forget_readers()
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    w.register(w.folder("contracts", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1}))
    try:
        r = w.post("/api/test/fact-faults", {"faults": [fault]})
        assert r.status_code == 200 and r.json()["faults"] == [fault]
        reply = ask(w, Q)
        assert reply.get("contract_facts_withheld", {}).get("reason") == fault and "16400" not in json.dumps(reply.get("citations"))
        w.post("/api/test/fact-faults", {"faults": []})
        assert facts_of(ask(w, Q))["monthly fee"]["value"] == "USD 16400"
    finally:
        test_faults._FAULTS.clear()


@pytest.mark.parametrize("recover", ["remove", "fix"])
def test_removing_or_fixing_a_file_that_was_not_read_reads_the_folder_again(w, monkeypatch, recover):
    """The answer withheld for an unread file says: fix the file or remove it from the folder, then ask again. That advice holds: the
    unread file is watched like a read one, and removing or fixing it reads the folder again."""
    from agentic_os.knowledge import fts_store
    from agentic_os.knowledge.extract import ExtractResult
    real = fts_store.FtsStore._extract

    def skipping(self, full, ext, budget=None):
        if full.endswith("Z9_Scan.txt") and Path(full).read_text() == "scan":
            return ExtractResult("skipped", "no_text_layer")
        return real(self, full, ext, budget)
    monkeypatch.setattr(fts_store.FtsStore, "_extract", skipping)
    d = w.folder("contracts", {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1, "Z9_Scan.txt": "scan"})
    w.register(d)
    first = ask(w, Q)
    assert first["contract_facts_withheld"]["reason"] == "not_indexed" and "Z9_Scan.txt" in first["text"]
    if recover == "remove":
        (d / "Z9_Scan.txt").unlink()
    else:
        _edit(d / "Z9_Scan.txt", "Schedule 9: archive of earlier invoices.")
    second = ask(w, Q)
    assert "16400" not in json.dumps(second.get("citations"))                  # never an answer from the pass that skipped the file
    _wait_reindexed(w)
    third = ask(w, Q)
    assert "contract_facts_withheld" not in third and facts_of(third)["monthly fee"]["value"] == "USD 16400"
