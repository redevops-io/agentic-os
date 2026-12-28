"""W0 of the user-context work: the defects found in the shipped desktop (r0prime-v0.1.8) when a person registers a folder.

Observed in the signed app: after a successful confirm the source listing, the overview and a connected agent's ``sources.search`` were all empty.
Root cause: the desktop runs ``LiveProjectionProvider``, whose ``sources()`` returned ``[]`` unconditionally and never read the desktop session view,
and ``sources.search`` ignored its query. The older tests used the sample provider and could not see it. These run on the production provider.
"""
from __future__ import annotations

import pytest

from tests._desktop_world import DesktopWorld, real_path
from agentic_os.projects_api import filter_source_references


@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch)


def mine(w, folder, **kw):
    return [s for s in w.listing(**kw) if s.get("location") == real_path(folder)]


def test_a_confirmed_folder_is_listed_on_the_production_provider(w):
    f = w.folder("my-notes", {"pricing.md": "# pricing\n"})
    assert w.listing() == []                                                   # nothing, and no fixtures, before
    r = w.register(f)
    assert r.status_code == 200, r.text
    assert len(mine(w, f)) == 1


def test_the_overview_lists_it_too(w):
    f = w.folder("my-notes")
    w.register(f)
    ov = w.get("/api/projects/main/overview").json()
    assert [s["location"] for s in ov["sources"]] == [real_path(f)]


def test_another_session_does_not_see_it_and_sign_out_ends_it(w):
    f = w.folder("my-notes")
    w.register(f)
    other, _ = w.session()
    assert mine(w, f, client=other) == []                                      # session-scoped, as designed
    assert len(mine(w, f)) == 1
    assert w.signout().status_code == 200
    assert mine(w, f, client=other) == []


def test_remove_ends_the_listing(w):
    f = w.folder("my-notes")
    w.register(f)
    sid = mine(w, f)[0]["source_id"]
    assert w.remove(sid).status_code == 200
    assert mine(w, f) == []


def test_a_connected_agent_finds_the_persons_live_source_by_name_and_only_with_the_grant(w):
    f = w.folder("pricing-notes")
    w.register(f)
    agent = w.connect_agent(["projects.read", "sources.read"])
    assert agent.invoke("sources.search", query="pricing")["output"] == []                 # the person has not authorized any source for this agent
    assert w.allow(agent).status_code == 200
    hit = agent.invoke("sources.search", query="pricing")
    assert hit["status"] == "ok" and [s["name"] for s in hit["output"]] == ["pricing-notes (this session only)"], hit
    miss = agent.invoke("sources.search", query="zzzz-nothing")
    assert miss["output"] == []
    allq = agent.invoke("sources.search", query="")
    assert [s["name"] for s in allq["output"]] == ["pricing-notes (this session only)"]
    blind = w.connect_agent(["projects.read"])
    assert blind.invoke("sources.search", query="pricing")["status"] != "ok"


def test_an_agents_view_ends_with_the_persons_removal_and_sign_out(w):
    f = w.folder("pricing-notes")
    w.register(f)
    agent = w.connect_agent()
    w.allow(agent)
    assert agent.invoke("sources.search", query="pricing")["output"]
    sid = mine(w, f)[0]["source_id"]
    w.remove(sid)
    assert agent.invoke("sources.search", query="pricing")["output"] == []
    w.register(f)
    assert agent.invoke("sources.search", query="pricing")["output"] == []                 # a new registration needs a new authorization
    w.allow(agent)
    assert agent.invoke("sources.search", query="pricing")["output"]
    w.signout()
    assert agent.invoke("sources.search", query="pricing")["output"] == []


def test_the_reference_filter_ranks_by_matching_words_and_treats_short_or_empty_queries_as_list_all():
    rows = [{"name": "Team wiki", "kind": "files", "location": "/a"}, {"name": "pricing rules", "kind": "files", "location": "/pricing/b"},
            {"name": "Customer pricing", "kind": "postgres", "location": "db"}]
    assert [r["name"] for r in filter_source_references(rows, "pricing rules")] == ["pricing rules", "Customer pricing"]
    assert filter_source_references(rows, "") == rows and filter_source_references(rows, "of a") == rows
    assert filter_source_references(rows, "nothing here") == []


# ── a folder whose name has a space in it: written in quotes, read as one path ───────────────────────────────
@pytest.mark.parametrize("text,expected", [
    ('use the files in "/Users/a/Library/Application Support/notes" as context', ["/Users/a/Library/Application Support/notes"]),
    ("use '/home/a/my docs' please", ["/home/a/my docs"]),
    ('use "C:\\Users\\a\\My Documents\\notes" as context', ["C:\\Users\\a\\My Documents\\notes"]),
    ('use "\\\\server\\share\\Team Notes" as context', ["\\\\server\\share\\Team Notes"]),
    ("use the files in /Users/a/notes as context", ["/Users/a/notes"]),                         # unquoted: exactly as before
    ('use "just a phrase" and /Users/a/notes', ["/Users/a/notes"]),                              # a quoted word that is not a path is not a folder
    ('use /Users/a/one and "/Users/a/two words"', ["/Users/a/one", "/Users/a/two words"]),
])
def test_the_proposer_reads_a_quoted_path_with_spaces_and_unquoted_paths_as_before(text, expected):
    from agentic_os.projects_api import propose_sources
    got = propose_sources("main", text)
    assert [s.location for s in got.sources if s.kind.value == "files"] == expected


def test_a_folder_with_a_space_in_its_name_can_be_registered_and_read(w):
    f = w.folder("Application Support/my notes", {"a.md": "the quokka tariff is 40 dollars\n"})
    assert w.register(f).status_code == 200
    assert [s["location"] for s in w.listing()] == [real_path(f)]
    said = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": "what is the quokka tariff"}).json()
    assert "40 dollars" in "\n".join(c["passage"] for c in said["citations"]) and "40 dollars" not in said["text"]          # quoted, in its own field
