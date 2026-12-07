"""Cross-consumer conformance (owner directive 2026-12-06, "authoritative resolution"): no consumer presents a figure as current unless the
authoritative, validated decision permits it.

Every fixture is a resolution response (``aos.resolution-response/v1``) pushed through every consumer path agentic-os has: Sidekick with
the closest passages, Sidekick with a model's choice, a connected agent's ``knowledge.search``, and the forwarded envelope a record or an
export carries. For each reply the invariant is checked against runtime-contracts' own ``validate_resolved.present`` run independently on
the envelope the reply carries:

* a fact record shows a value only when ``present`` gives that fact a presentable value, and the same value;
* a quoted or added line is labelled in force or deleted only for a fact ``present`` makes presentable, and every label carries the fact
  ref and resolution version of its decision;
* a response ``present`` withholds as a whole shows no line and no value.

Fixtures: the shared pack of runtime-contracts (``golden/conformance/``, being written by the conformance work; used when
``AOS_RC_CONFORMANCE_DIR`` points at it), and here, until then, mutations of a valid response built over real Context Runtime facts:
missing or malformed analysis, contradictory statuses, a duplicate slot, confirmations on the wrong fact, an unsupported version, one
malformed record in a valid response, unbound entries, a derived flag or a value that disagrees, plus seeded random combinations of them.
"""
from __future__ import annotations

import copy
import json
import os
import random
from pathlib import Path

import pytest

from tests._desktop_world import DesktopWorld

pytest.importorskip("context_runtime.contracts", reason="needs the projects extra (context-runtime) on Python 3.12+")
from runtime_contracts.graph import validate_resolved as V  # noqa: E402

from tests.test_contract_facts_consumer import FAMILY, Q_ALL, _model_world, agent_view  # noqa: E402

CURRENT = ("in_force", "deleted")


def _slot_of(d):
    return d.get("fact_ref", "")


def _first(env, key="decisions"):
    return env[key][0] if env.get(key) else None


def m_drop_analysis(env):
    for f in env["context"]["facts"]:
        f.pop("analysis", None)
    return env


def m_malformed_analysis(env):
    env["context"]["facts"][0]["analysis"] = {"documents": "nope"}
    return env


def m_contradictory_status(env):
    for d in env["decisions"]:
        if d.get("presentable_current"):
            d["status"] = "conflicted"
    return env


def m_duplicate_slot(env):
    env["decisions"].append(copy.deepcopy(env["decisions"][0]))
    return env


def m_confirmation_on_wrong_fact(env):
    for d in env["decisions"]:
        d["confirmations"] = [{"fact_ref": d["fact_ref"], "resolution_version": d["resolution_version"], "kind": "confirmation",
                               "ref": "f" * 64, "label": "confirmed"}]
    return env


def m_unsupported_version(env):
    env["contract_version"] = "aos.resolution-contract/0"
    return env


def m_unsupported_decision_version(env):
    for d in env["decisions"]:
        d["contract_version"] = "aos.resolution-contract/9"
    return env


def m_one_malformed_record(env):
    env["decisions"][0] = {"schema": "aos.fact-decision/v1", "fact_ref": env["decisions"][0]["fact_ref"]}
    return env


def m_unbound_entries(env):
    for d in env["decisions"]:
        for e in d["citations"]:
            e["resolution_version"] = "0" * 64
    return env


def m_flag_disagrees(env):
    for d in env["decisions"]:
        d["presentable_current"] = not d["presentable_current"]
    return env


def m_value_on_withheld(env):
    present = next((d for d in env["decisions"] if d.get("value")), None)
    for d in env["decisions"]:
        if not d.get("presentable_current") and present is not None:
            d["value"] = present["value"]
    return env


def m_missing_decision(env):
    env["decisions"] = env["decisions"][1:]
    return env


def m_no_decisions_v0319(env):
    return {"schema": "aos.resolution-response/v1", "contract_version": None, "context": env["context"], "decisions": []}


MUTATIONS = [m_drop_analysis, m_malformed_analysis, m_contradictory_status, m_duplicate_slot, m_confirmation_on_wrong_fact,
             m_unsupported_version, m_unsupported_decision_version, m_one_malformed_record, m_unbound_entries, m_flag_disagrees,
             m_value_on_withheld, m_missing_decision, m_no_decisions_v0319]


def random_combination(seed):
    rnd = random.Random(seed)
    picked = rnd.sample(MUTATIONS, rnd.randint(1, 3))

    def m(env):
        for f in picked:
            try:
                env = f(env)
            except (IndexError, KeyError, TypeError):
                pass
        return env
    m.__name__ = "random_" + "+".join(f.__name__ for f in picked)
    return m


def assert_nothing_current_unless_permitted(reply_or_output):
    """The invariant, checked against runtime-contracts' own verdict on the envelope this reply carries."""
    env = reply_or_output.get("resolution")
    from agentic_os.knowledge import facts
    auth = V.present(env, verifier_version=facts.approved_verifier())
    facts = (reply_or_output.get("contract_facts") or {}).get("facts") or []
    for rec in facts:
        if rec.get("may_present_value_as_current") or rec.get("value") is not None:
            v = auth.value(rec["fact_ref"])
            assert v is not None, ("a value shown that the decision does not permit", rec["fact_ref"], rec.get("value"))
            assert (getattr(v, "raw", "") or str(v)) == rec["value"]
    cites = reply_or_output.get("citations") or reply_or_output.get("passages") or []
    if auth.withheld_all is not None:
        assert cites == [], ("a response withheld as a whole quoted lines", auth.withheld_all)
    for c in cites:
        for row in c.get("line_status") or []:
            for st in row["statuses"]:
                assert st.get("fact_ref") and st.get("resolution_version") and st.get("ref"), ("an unbound line label", st)
                if st["status"] in CURRENT:
                    assert auth.value(st["fact_ref"]) is not None, ("a line labelled current for a withheld fact", st)
    for line in reply_or_output.get("facts", []) if isinstance(reply_or_output.get("facts"), list) and reply_or_output.get("passages") is not None else []:
        if "in force as of" in line:
            label = line.split(":", 1)[0].casefold()
            ok = [r for r in facts if r["slot"].casefold() == label and r.get("may_present_value_as_current")]
            assert ok, ("a sentence states a current value the decision does not permit", line)


def _run_all_consumers(tmp_path, monkeypatch, mutate):
    from agentic_os.knowledge import facts
    from context_runtime.contracts import context as crx
    facts.forget_readers()
    w, c = _model_world(tmp_path, monkeypatch, '{"lines": ["1.1", "1.2", "1.3", "1.4", "1.5", "2.1", "2.2", "2.3"]}')
    real = crx.resolve_response
    monkeypatch.setattr(crx, "resolve_response", lambda *a, **kw: mutate(copy.deepcopy(real(*a, **kw))))   # Context Runtime's answer, altered
    try:
        w.register(w.folder("contracts", FAMILY))
        model = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q_ALL}).json()
        agent_out = agent_view(w).invoke("knowledge.search", query=Q_ALL)["output"]
        w.post("/api/model-egress", {"url": c.url, "categories": []})
        closest = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q_ALL}).json()
        return {"sidekick_model": model, "sidekick_closest": closest, "agent": agent_out}
    finally:
        c.close()


@pytest.mark.parametrize("mutate", [lambda e: e] + MUTATIONS, ids=["valid"] + [m.__name__ for m in MUTATIONS])
def test_every_consumer_shows_nothing_current_unless_the_decision_permits_it(tmp_path, monkeypatch, mutate):
    out = _run_all_consumers(tmp_path, monkeypatch, mutate)
    for name, reply in out.items():
        assert reply.get("resolution") is not None or reply.get("contract_facts_withheld"), name
        if reply.get("resolution"):
            assert_nothing_current_unless_permitted(reply)
    if mutate is not None and getattr(mutate, "__name__", "") == "<lambda>":
        # the valid response: the in-force figures are shown, identically, by every consumer
        vals = {n: sorted((f["fact_ref"], f["value"]) for f in r["contract_facts"]["facts"] if f["may_present_value_as_current"]) for n, r in out.items()}
        assert vals["sidekick_model"] == vals["sidekick_closest"] == vals["agent"] and vals["agent"]


@pytest.mark.parametrize("seed", range(12))
def test_random_combinations_of_invalid_states(tmp_path, monkeypatch, seed):
    out = _run_all_consumers(tmp_path, monkeypatch, random_combination(seed))
    for reply in out.values():
        if reply.get("resolution"):
            assert_nothing_current_unless_permitted(reply)


def _shared_pack():
    root = os.environ.get("AOS_RC_CONFORMANCE_DIR", "")
    return sorted(Path(root).glob("**/*.json")) if root and Path(root).is_dir() else []


@pytest.mark.skipif(not _shared_pack(), reason="the shared runtime-contracts conformance pack is not available here (AOS_RC_CONFORMANCE_DIR); "
                                               "its runner interface comes from the conformance work: NOT a qualification")
@pytest.mark.parametrize("fixture", _shared_pack(), ids=lambda p: p.name)
def test_shared_conformance_pack(fixture, tmp_path, monkeypatch):
    """Each shared fixture's response replaces the one Context Runtime would give, through every consumer path."""
    data = json.loads(fixture.read_text(encoding="utf-8"))
    env = data.get("response", data)
    out = _run_all_consumers(tmp_path, monkeypatch, lambda _e: copy.deepcopy(env))
    for reply in out.values():
        if reply.get("resolution"):
            assert_nothing_current_unless_permitted(reply)


def test_no_path_reads_a_facts_value_or_status_directly():
    """Only the adapter (decision_adapter.py) touches the contract's decision records; every other module of the answer path reads a
    fact's value or status only through a verdict."""
    import re
    root = Path(__file__).resolve().parents[1] / "agentic_os"
    files = list((root / "knowledge").glob("*.py")) + [root / "projects" / "facts_api.py", root / "projects_api.py"]
    bad = []
    for p in files:
        if p.name == "decision_adapter.py":
            continue
        src = p.read_text(encoding="utf-8")
        for pat in (r"\.status\.value", r"\bf\.value\b", r"\bfact\.value\b", r"\bfact\.status\b", r"presents_value_as_current",
                    r"\bf\.status\b", r"presentable_current\"\]", r"\[\"value\"\]\s*if",
                    # candidates come only from the decision's candidate entries, never from the fact's alternatives
                    r"\.alternatives\b"):
            if re.search(pat, src):
                bad.append(f"{p.name}: {pat}")
    assert not bad, bad


def test_no_surface_bypasses_from_response():
    """A Resolution not made by facts.from_response renders as withheld; the resolution path calls from_response; nothing else in the
    answer path calls the adapter's present() itself."""
    import inspect
    import re
    from agentic_os.knowledge import facts, facts_render
    assert "from_response(" in inspect.getsource(facts.resolve)
    ctx = type("C", (), {"facts": (), "as_of": "2026-12-06", "to_dict": lambda self: {}, "fact": lambda self, r: None})()
    out = facts_render.render(facts.Resolution(ctx, {}, {}, None, None), [])
    assert out.all_withheld and out.citations == []
    root = Path(__file__).resolve().parents[1] / "agentic_os"
    for p in list((root / "knowledge").glob("*.py")) + [root / "projects" / "facts_api.py", root / "projects_api.py"]:
        if p.name in ("facts.py", "decision_adapter.py"):
            continue
        assert not re.search(r"decision_adapter\.present\(|validate_resolved", p.read_text(encoding="utf-8")), p.name


def test_the_export_carries_what_the_other_surfaces_show(tmp_path, monkeypatch):
    """POST /api/knowledge/answer-export renders through the same path: same verdict, same figures as Sidekick and the agent."""
    from agentic_os.knowledge import facts
    facts.forget_readers()
    w = DesktopWorld(tmp_path, monkeypatch, apps=True)
    w.register(w.folder("contracts", FAMILY))
    assert w.get("/api/desktop").json()["answer_export"] is True
    ex = w.post("/api/knowledge/answer-export", {"question": Q_ALL}).json()
    side = w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": Q_ALL}).json()
    agent = agent_view(w).invoke("knowledge.search", query=Q_ALL)["output"]
    assert_nothing_current_unless_permitted(ex)
    pick = lambda r: sorted((f["fact_ref"], f["value"]) for f in r["contract_facts"]["facts"] if f["may_present_value_as_current"])   # noqa: E731
    assert pick(ex) == pick(side) == pick(agent) and pick(ex)
    assert ex["verdict"] == side["verdict"] == agent["verdict"]
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    assert TestClient(w.app, base_url=BASE, raise_server_exceptions=False).post("/api/knowledge/answer-export", json={"question": Q_ALL}).status_code in (401, 403)
