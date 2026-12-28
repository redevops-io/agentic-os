"""No consumer of the pending reader can take a state that is not an answer for an empty one.

The reader (agentic_os/projects/pending.py) answers ok, unavailable, stale, forbidden or unsupported. "Nothing needs you" is a true sentence only for
ok with no cards. Here: the type refuses to hand out a list for any other state; the source of every consumer is read to check that none touches a
list in a function that does not look at the state; and each consumer, on the real app, is driven through each state and must say it cannot tell.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from agentic_os.projects import approval_center
from agentic_os.projects.pending import (FORBIDDEN, OK, STALE, UNAVAILABLE, UNSUPPORTED, NotAnswered, Pending, PendingDecisions, unsupported)
from tests._desktop_world import DesktopWorld
from tests.test_pending_decisions_matrix import CANNOT, NOTHING, PROJECT, ask, connect, propose

REPO = Path(__file__).resolve().parent.parent
LISTS = {"cards", "waiting", "dismissals", "recent", "count", "last_known"}
STATE_LOOKS = {"state", "nothing", "answered", "cannot_tell"}
READER_NAMES = {"pending", "read", "seen", "got", "p"}


def card(ref="writes/x", dismissal=False):
    source, _, rid = ref.partition("/")
    return approval_center.Card(source=source, id=rid, title="t", application="Applications", state="pending", state_words="Waiting for a decision",
                                waiting=True, requires_dismissal=dismissal)


# ── the type ──────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("state", [UNAVAILABLE, STALE, FORBIDDEN, UNSUPPORTED])
def test_a_state_that_is_not_an_answer_has_no_list_and_is_never_nothing(state):
    p = Pending(state, held=(card(),) if state == STALE else (), reason="because", as_of=1.0 if state == STALE else None)
    assert p.nothing is False and p.answered is False and p.cannot_tell() and p.cannot_tell().lower().startswith("i cannot")
    for name in ("cards", "waiting", "dismissals", "recent", "count"):
        with pytest.raises(NotAnswered):
            getattr(p, name)
    if state == STALE:
        assert len(p.last_known) == 1
    else:
        with pytest.raises(NotAnswered):
            p.last_known
    d = p.as_dict()
    assert d["authoritative"] is False and (d["count"] is None) == (state != STALE)


def test_only_an_ok_answer_with_nothing_is_nothing():
    assert Pending(OK).nothing is True and Pending(OK).cards == () and Pending(OK).count == 0 and Pending(OK).cannot_tell() == ""
    assert Pending(OK, (card(),)).nothing is False
    assert Pending(OK, (card("writes/a"), card("writes/b", True))).waiting[0].ref == "writes/a"
    assert [c.ref for c in Pending(OK, (card("writes/a"), card("writes/b", True))).dismissals] == ["writes/b"]
    assert unsupported().state == UNSUPPORTED and "no pending reader for this deployment" in unsupported().cannot_tell()


# ── the source of every consumer ──────────────────────────────────────────────────────────────────────────────
CONSUMERS = ["agentic_os/projects_api.py", "agentic_os/projects/desktop_api.py", "agentic_os/today.py", "agentic_os/dashboards/build.py",
             "agentic_os/dashboards/service.py", "agentic_os/dashboards/builders/ops.py", "agentic_os/projects/app_state.py"]


def _functions(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _reader_attrs(fn, names):
    """Attribute reads ``<reader>.<name>`` in this function body, not counting nested functions' own."""
    out = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Attribute) and node.attr in names and (
                (isinstance(node.value, ast.Name) and node.value.id in READER_NAMES) or (isinstance(node.value, ast.Attribute) and node.value.attr == "pending")):
            out.append(node)
    return out


@pytest.mark.parametrize("path", CONSUMERS)
def test_no_consumer_reads_a_list_of_the_reader_in_a_function_that_never_looks_at_the_state(path):
    tree = ast.parse((REPO / path).read_text())
    bad = []
    for fn in _functions(tree):
        if _reader_attrs(fn, LISTS) and not _reader_attrs(fn, STATE_LOOKS):
            bad.append(f"{path}:{fn.lineno} {fn.name}")
    assert bad == [], bad


def test_the_guard_itself_sees_a_consumer_that_does_not_look():
    tree = ast.parse("def f(pending):\n    return len(pending.cards)\n\ndef g(pending):\n    if pending.nothing:\n        return 0\n    return pending.cards\n")
    seen = [fn.name for fn in _functions(tree) if _reader_attrs(fn, LISTS) and not _reader_attrs(fn, STATE_LOOKS)]
    assert seen == ["f"]


def test_the_only_place_that_asks_the_approval_center_for_a_listing_is_the_reader():
    hits = []
    for path in sorted((REPO / "agentic_os").rglob("*.py")):
        text = path.read_text()
        if "center.listing(" in text and path.name not in ("pending.py", "approval_center.py"):
            hits.append(str(path.relative_to(REPO)))
    # the hosted sign-in pages list their own session's cards for their own HTML (they print the center's problems; they never say "nothing needs you")
    assert hits == ["agentic_os/projects/approval_pages.py"], hits


def test_every_consumer_of_the_providers_reader_is_one_that_is_tested_below():
    src = (REPO / "agentic_os/projects_api.py").read_text()
    assert src.count("_read_pending(") == 4          # its definition, and the three consumers: priorities, attention and the provider's own ``pending()`` (the dashboards)
    assert "pending_decisions()" in src and src.count("pending_decisions()") == 1


# ── each consumer, each state, on the real app ───────────────────────────────────────────────────────────────
@pytest.fixture
def w(tmp_path, monkeypatch):
    return DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_AUTHORITY_DB": str(tmp_path / "authority.db"),
                                                              "AGENTIC_OS_REPLAY_DB": str(tmp_path / "replay.db")})


def make(state, reason="a reason"):
    stale = state == STALE
    return Pending(state, held=(card("writes/known"),) if stale else (), reason=reason, as_of=1_700_000_000.0 if stale else None)


def force(w, monkeypatch, state):
    monkeypatch.setattr(w.app.state.pending_decisions, "read", lambda person, **k: make(state) if person is not None else Pending(FORBIDDEN, reason="not you"))


@pytest.mark.parametrize("state", [UNAVAILABLE, STALE, UNSUPPORTED])
def test_every_surface_says_it_cannot_tell_and_none_says_nothing(w, monkeypatch, state):
    force(w, monkeypatch, state)
    text = ask(w)["text"]
    feed = w.get(f"/api/projects/{PROJECT}/today").json()
    note = w.get(f"/api/projects/{PROJECT}/today/notifications").json()
    prio = w.get(f"/api/projects/{PROJECT}/priorities").json()
    att = w.get(f"/api/projects/{PROJECT}/attention").json()
    approvals = w.get("/api/approvals").json()
    for said in (text, prio["summary"]):
        assert "Nothing needs you" not in said and "cannot" in said, said
    assert prio["pending"]["state"] == state and prio["pending"]["authoritative"] is False
    assert "Nothing needs you" not in feed["headline"] and "Nothing needs you" not in note["summary"]
    assert any(a["kind"] == "unavailable" and "cannot" in a["title"] for a in att)
    assert approvals["status"]["state"] == state and approvals["status"]["authoritative"] is False
    assert approvals["problems"] and (approvals["waiting"] == [] or state == STALE)
    dash = w.get("/api/dashboards/portfolio").json()
    metric = next(m for pn in dash["panels"] if pn["id"] == "summary" for m in pn["metrics"] if m["id"] == "needs_you")
    if state == STALE:
        assert metric["value"] == 1 and [x["state"] for x in dash["sources"] if x["id"] == "approvals"] == ["stale"]
    else:
        assert metric["value"] is None and metric["unknown"] == "source_unavailable" and "cannot tell" in dash["summary"] and "0 item(s)" not in dash["summary"]
    if state == STALE:
        assert "waiting at" in text and "out of date" in feed["headline"]
    else:
        assert feed["headline"].startswith(("I cannot tell right now", "I cannot tell here")) and feed["counts"]["needs_action"] == 0


def test_a_caller_who_is_forbidden_is_told_nothing_about_the_persons_approvals_and_nothing_is_said_to_be_empty(w, monkeypatch):
    force(w, monkeypatch, FORBIDDEN)
    # the reader, asked for no person, answers forbidden and the provider's surface turns that into "cannot tell"
    from agentic_os.projects_api import _with_waiting_approvals, _approval_attention
    gone = lambda: Pending(FORBIDDEN, reason="approvals are shown only to the person at the app")       # noqa: E731
    out = _with_waiting_approvals({"summary": "Nothing needs you right now.", "surfaced": []}, gone)
    assert out["summary"].startswith("I cannot tell right now") and out["surfaced"] == [] and out["pending"]["authoritative"] is False
    assert _approval_attention(gone) == []                      # the attention rows say nothing of them: it is not that caller's to know


def test_a_deployment_without_a_pending_reader_cannot_tell_it_does_not_say_nothing():
    from agentic_os.projects_api import _approval_attention, _with_waiting_approvals
    out = _with_waiting_approvals({"summary": "Nothing needs you right now.", "surfaced": []}, None)
    assert out["summary"] == "I cannot tell here (no pending reader for this deployment)." and out["pending"]["state"] == UNSUPPORTED
    rows = _approval_attention(None)
    assert [r["kind"] for r in rows] == ["unavailable"] and "cannot tell here" in rows[0]["title"]


def test_ok_with_cards_and_dismissals_still_lists_them_all():
    from agentic_os.projects_api import _with_waiting_approvals
    p = Pending(OK, (card("writes/a"), card("writes/b", True)))
    out = _with_waiting_approvals({"summary": "", "surfaced": []}, lambda: p)
    assert out["summary"].startswith("1 approval is waiting for you. 1 item needs dismissal.") and len(out["surfaced"]) == 2
    assert [i["requires_dismissal"] for i in out["surfaced"]] == [False, True]


def test_the_portfolio_dashboard_for_a_caller_who_is_forbidden_is_unauthorized_not_zero(w, monkeypatch):
    monkeypatch.setattr(w.app.state.pending_decisions, "read", lambda person, **k: Pending(FORBIDDEN, reason="approvals are shown only to the person at the app"))
    dash = w.get("/api/dashboards/portfolio").json()
    metric = next(m for pn in dash["panels"] if pn["id"] == "summary" for m in pn["metrics"] if m["id"] == "needs_you")
    assert metric["value"] is None and metric["unknown"] == "unauthorized" and "0 item(s)" not in dash["summary"]
    assert [x["state"] for x in dash["sources"] if x["id"] == "approvals"] == ["unauthorized"]


def test_the_shared_attention_source_never_holds_the_persons_approvals_or_the_state_row(w):
    propose(w)
    got = w.get("/api/dashboards/missions").json()          # built from the cached attention source plus the per-request approvals source
    assert any(x["id"] == "approvals" for x in got["sources"])
    from agentic_os.dashboards.sources import Context, attention

    class Provider:
        def attention(self, _pid):
            return [{"id": "approval:writes/x", "kind": "approval", "title": "t"}, {"id": "approvals:unavailable", "kind": "unavailable", "title": "u"},
                    {"id": "host:vault", "kind": "reconnect", "title": "Vault"}]
    class Config:
        def project_for_product(self, _p):
            return ""
    rows = attention(Context(provider=Provider(), config=Config(), store=None, default_project="main")).records
    assert [r.id for r in rows] == ["host:vault"]


def test_the_tray_shows_nothing_only_when_the_server_says_exactly_nothing():
    """The desktop shell's tray tooltip is a consumer too (it reads the content-free Today notifications): a count of 0 with any other summary is shown as it is."""
    rust = (REPO / "deploy/desktop-shell-main/src-tauri/src/main.rs").read_text()
    assert 'Some(c) if c.summary != "Nothing needs you" => format!("ReDevOps — {}", c.summary)' in rust
    from agentic_os.today import _nothing_summary
    assert _nothing_summary({"pending": {"state": "ok"}}) == "Nothing needs you"
    assert _nothing_summary(None) == "Nothing needs you"
    for state in ("unavailable", "stale", "forbidden", "unsupported"):
        assert _nothing_summary({"pending": {"state": state, "cannot_tell": "I cannot tell right now (x)"}}) != "Nothing needs you"
